"""CPU-only stand-in for a vLLM OpenAI-compatible server.

It streams fake tokens with a configurable time to first token (TTFT) and
inter-token latency (ITL), so the gateway, the benchmarks and CI can run
without a GPU. It is a plain ASGI app served by uvicorn, like vLLM's own
API server.

Per-request overrides (headers), useful for tests and fault injection:

    X-Mock-TTFT-Ms:    delay before the first token
    X-Mock-ITL-Ms:     delay between tokens
    X-Mock-Fail-After: abort the connection after N tokens (simulated crash)

With a prefix cache (off by default, see prefix_cache.py) the first token also
waits for each uncached block of the prompt. POST /reset_prefix_cache empties
it, like vLLM's development endpoint.

With max_running set (off by default), at most that many requests run and the
rest wait in arrival order, as in vLLM's scheduler. A stream gets its status
line at once, even if it has to wait. A prompt is looked up in the prefix cache
when its request gets a slot.

GET /metrics has vLLM's names, labels and buckets for what the mock models: who
runs and who waits, the prefix cache, and the queue, prefill and inter-token
times. As in vLLM, the first two times are recorded when a request finishes, so
never for a cancelled one, and the last with every token that is sent. An answer
that is not streamed is made in one go and has no inter-token times.

Not modelled: load does not slow the mock down. In a real engine all requests of
a step share the GPU, so prefills delay each other and the running streams. Here
each request takes its TTFT and ITL however many run beside it, and only waiting
for a slot makes it slower.

With Config.kv_events set, it publishes what its cache stores and evicts, as
vLLM does (kvevents.py): one batch when a prompt's prefill ends or a request
ends, with every change since the last one. So nothing is published while the
server is idle, and a reset shows up only with the next request. To make events
go wrong, POST /mock/kv-events with any of these. The answer is what is set.

    {"lose": 2}        the next 2 batches are not sent live, only replayed
    {"repeat": 1}      the next batch is sent live twice
    {"delay_ms": 300}  every batch from now on is sent 300 ms late

A request with "vllm_xargs": {"kv_cache_report_mode": "full"} in its body also
reports the cached blocks it reuses, as vLLM does (prefix_cache.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from bisect import bisect_left
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import asdict, dataclass
from itertools import islice
from typing import TYPE_CHECKING, Any

from mockworker.prefix_cache import BLOCK_TOKENS, PrefixCache, count_tokens

if TYPE_CHECKING:
    from mockworker.kvevents import Publisher

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]

MAX_BODY_BYTES = 8 << 20

# vLLM 0.34.0's bucket bounds, in seconds.
_REQUEST_BUCKETS = (
    0.3, 0.5, 0.8, 1.0, 1.5, 2.0, 2.5, 5.0, 10.0, 15.0, 20.0, 30.0, 40.0, 50.0, 60.0,
    120.0, 240.0, 480.0, 960.0, 1920.0, 7680.0,
)  # fmt: skip
_TOKEN_BUCKETS = (
    0.01, 0.025, 0.05, 0.075, 0.1, 0.15, 0.2, 0.3, 0.4, 0.5, 0.75, 1.0, 2.5, 5.0, 7.5, 10.0, 20.0, 40.0, 80.0,
)  # fmt: skip


@dataclass
class Config:
    """Default behaviour. Durations are in seconds."""

    model: str = "mock-model"
    ttft: float = 0.050  # latencies in the range of a small model on one GPU
    itl: float = 0.015
    default_tokens: int = 16
    max_tokens: int = 4096
    max_running: int = 0  # requests that run at once, the rest wait; 0 = unlimited
    fail_after: int = 0  # 0 = never
    cache_blocks: int = 0  # prefix cache size; 0 = no cache
    prefill_per_block: float = 0.0  # added to ttft for each uncached block of the prompt
    kv_events: str = ""  # where to publish cache events: ipc://PATH or tcp://*:PORT; "" = nowhere
    kv_events_replay: str = ""  # where to answer requests for past events
    kv_events_buffer: int = 10_000  # how many past batches to keep for that


@dataclass(frozen=True)
class Stats:
    """Requests counted by how they ended."""

    started: int = 0
    completed: int = 0
    cancelled: int = 0
    failed: int = 0


class _ClientGone(Exception):
    pass


class _Queue:
    """The requests in the server, in arrival order. The first max_running hold
    a slot and the others wait. A slot is only a place in this order, so it
    cannot be lost: every request that leaves moves the ones behind it up."""

    def __init__(self, max_running: int) -> None:
        self._size = max_running or sys.maxsize
        self._slots: dict[asyncio.Future[float], None] = {}

    @property
    def running(self) -> int:
        return min(len(self._slots), self._size)

    @property
    def waiting(self) -> int:
        return len(self._slots) - self.running

    def enter(self) -> asyncio.Future[float]:
        """Adds a request. The future gives the time at which it got its slot."""
        slot: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        self._slots[slot] = None
        if len(self._slots) <= self._size:
            slot.set_result(time.monotonic())
        return slot

    def leave(self, slot: asyncio.Future[float]) -> None:
        """Removes a request, whether it ran or still waited."""
        del self._slots[slot]
        last = next(islice(self._slots, self._size - 1, None), None)
        if last is not None and not last.done():
            last.set_result(time.monotonic())


class _Histogram:
    def __init__(self, name: str, bounds: tuple[float, ...]) -> None:
        self._name = name
        self._bounds = bounds
        self._counts = [0] * (len(bounds) + 1)  # per bucket; the last is everything above the bounds
        self._sum = 0.0

    def observe(self, seconds: float) -> None:
        self._counts[bisect_left(self._bounds, seconds)] += 1
        self._sum += seconds

    def lines(self, labels: str) -> list[str]:
        out, total = [f"# TYPE {self._name} histogram"], 0
        for bound, n in zip((*self._bounds, "+Inf"), self._counts, strict=True):
            total += n
            out.append(f'{self._name}_bucket{{{labels},le="{bound}"}} {total}')
        return [*out, f"{self._name}_sum{{{labels}}} {self._sum}", f"{self._name}_count{{{labels}}} {total}"]


class Server:
    """ASGI app. Counters are only touched on the event loop thread."""

    def __init__(self, cfg: Config | None = None, log: logging.Logger | None = None) -> None:
        self.cfg = cfg or Config()
        self.log = log or logging.getLogger("mockworker")
        self._started = self._completed = self._cancelled = self._failed = 0
        self._seq = 0
        self.cache = PrefixCache(self.cfg.cache_blocks, events=bool(self.cfg.kv_events))
        self._publisher: Publisher | None = None
        self._queue = _Queue(self.cfg.max_running)
        self._start_time = time.time()
        self._queue_time = _Histogram("vllm:request_queue_time_seconds", _REQUEST_BUCKETS)
        self._prefill_time = _Histogram("vllm:request_prefill_time_seconds", _REQUEST_BUCKETS)
        self._token_time = _Histogram("vllm:inter_token_latency_seconds", _TOKEN_BUCKETS)

    def start(self) -> None:
        """Opens the addresses for cache events, if there are any to publish.
        Under uvicorn with lifespan="on" the server calls this and close()
        itself. With "off" the caller has to. A closed server stays closed: an
        engine that restarts is a new Server."""
        if not self.cfg.kv_events:
            return
        if self._publisher is None:
            # Here, so that a mock without events needs neither package.
            from mockworker.kvevents import Publisher

            self._publisher = Publisher(self.cfg.kv_events, self.cfg.kv_events_replay, self.cfg.kv_events_buffer)
        elif self._publisher.closed:
            raise RuntimeError("a closed server cannot start again: create a new Server")

    def close(self) -> None:
        """Frees the addresses. They can be used again when this returns."""
        if self._publisher is not None:
            self._publisher.close()

    def stats(self) -> Stats:
        return Stats(self._started, self._completed, self._cancelled, self._failed)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await receive()  # startup
            await asyncio.to_thread(self.start)
            await send({"type": "lifespan.startup.complete"})
            await receive()  # shutdown
            await asyncio.to_thread(self.close)
            await send({"type": "lifespan.shutdown.complete"})
            return
        if scope["type"] != "http":
            return
        if self.cfg.kv_events and self._publisher is None:
            raise RuntimeError('to publish cache events, call start() first or run with lifespan="on"')
        if self._publisher is not None and self._publisher.closed:
            raise RuntimeError("this server is closed and publishes no cache events any more: create a new one")
        method, path = scope["method"], scope["path"]
        if method == "GET" and path == "/health":
            await _respond(send, 200, b"")
        elif method == "GET" and path == "/v1/models":
            await _respond_json(send, 200, self._models())
        elif method == "GET" and path == "/metrics":
            await _respond(send, 200, self._metrics().encode(), b"text/plain; version=0.0.4")
        elif method == "POST" and path == "/reset_prefix_cache":
            await _respond_json(send, 200, {"success": self.cache.reset()})
        elif method == "POST" and path == "/mock/kv-events" and self._publisher is not None:
            await self._set_faults(self._publisher, receive, send)
        elif method == "POST" and path in ("/v1/completions", "/v1/chat/completions"):
            await self._complete(scope, receive, send, chat=path == "/v1/chat/completions")
        else:
            await _respond(send, 404, b"404 page not found\n", b"text/plain; charset=utf-8")

    async def _set_faults(self, publisher: Publisher, receive: Receive, send: Send) -> None:
        try:
            publisher.faults.update(json.loads(await _read_body(receive)))
        except _ClientGone:
            return
        except (ValueError, RecursionError) as e:
            await _respond_json(send, 400, {"error": str(e)})
            return
        await _respond_json(send, 200, asdict(publisher.faults))

    def _publish(self) -> None:
        """Sends the cache's changes since the last call, whichever request made them."""
        events = self.cache.take_events()
        if events and self._publisher is not None:
            self._publisher.publish(events)

    async def _complete(self, scope: Scope, receive: Receive, send: Send, chat: bool) -> None:
        try:
            req = json.loads(await _read_body(receive))
            if not isinstance(req, dict):
                raise ValueError("body is not a JSON object")
        except _ClientGone:
            return
        except (ValueError, RecursionError):  # json.JSONDecodeError, or nested too deeply
            await _respond_json(send, 400, {"error": "invalid JSON body"})
            return

        n = req.get("max_tokens") or 0
        if not isinstance(n, int) or n <= 0:
            n = self.cfg.default_tokens
        n = min(n, self.cfg.max_tokens)
        model = req.get("model") or self.cfg.model
        ttft, itl, fail_after = self._params(scope)
        self._seq += 1
        mock_id = f"mock-{self._seq}"
        self._started += 1
        fields = {"request_id": _header(scope, b"x-request-id"), "mock_id": mock_id}

        prompt = _prompt(req)
        blocks: list[bytes] = []

        # The body is fully read, so the next receive() only returns when the
        # client disconnects (or after the response is complete).
        watcher = asyncio.create_task(_wait_disconnect(receive))

        async def sleep(seconds: float) -> bool:
            """Wait, or stop early if the client goes away. True if the full time elapsed."""
            if seconds <= 0:
                await asyncio.sleep(0)
                return not watcher.done()
            done, _ = await asyncio.wait({watcher}, timeout=seconds)
            return not done

        arrived = time.monotonic()
        slot = self._queue.enter()
        try:
            if req.get("stream"):
                # Before the slot, like vLLM: a client cannot tell from its status line that it has to wait.
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"text/event-stream"), (b"cache-control", b"no-cache")],
                    }
                )
            if not slot.done():
                await asyncio.wait({watcher, slot}, return_when=asyncio.FIRST_COMPLETED)
            if watcher.done():  # even if it got a slot at the same moment
                self._cancelled += 1
                self.log.info("cancelled while waiting", extra={"fields": fields})
                return
            blocks, uncached = self.cache.admit(prompt, report_reuse=_reports_reuse(req))
            usage = _usage(count_tokens(prompt), uncached, n)
            ttft += uncached / BLOCK_TOKENS * self.cfg.prefill_per_block

            if not req.get("stream"):
                prefilled = await sleep(ttft)
                first_token = time.monotonic()
                if prefilled:
                    self._publish()
                if not prefilled or not await sleep(n * itl):
                    self._cancelled += 1
                    self.log.info("cancelled before response", extra={"fields": fields})
                    return
                await _respond_json(send, 200, _full_response(mock_id, model, chat, n, usage))
                self._finish(arrived, slot.result(), first_token)
                return

            if not await sleep(ttft):
                self._cancelled += 1
                self.log.info("cancelled during prefill", extra={"fields": fields})
                return
            first_token = last_token = time.monotonic()
            self._publish()
            for i in range(n):
                if fail_after > 0 and i == fail_after:
                    self._failed += 1
                    self.log.warning("simulated crash", extra={"fields": {**fields, "after_tokens": i}})
                    # Return without finishing the chunked body: uvicorn then
                    # closes the socket, like a dying process.
                    return
                if i > 0 and not await sleep(itl):
                    self._cancelled += 1
                    self.log.info("cancelled during decode", extra={"fields": {**fields, "tokens_sent": i}})
                    return
                if i > 0:
                    now = time.monotonic()
                    self._token_time.observe(now - last_token)
                    last_token = now
                await _send_event(send, _chunk(mock_id, model, chat, i, "length" if i == n - 1 else None))
            if (req.get("stream_options") or {}).get("include_usage"):
                await _send_event(send, _usage_chunk(mock_id, model, chat, usage))
            await send({"type": "http.response.body", "body": b"data: [DONE]\n\n", "more_body": False})
            self._finish(arrived, slot.result(), first_token)
        finally:
            watcher.cancel()
            self._queue.leave(slot)
            self.cache.free(blocks)
            self._publish()

    def _finish(self, arrived: float, got_slot: float, first_token: float) -> None:
        self._completed += 1
        self._queue_time.observe(got_slot - arrived)
        self._prefill_time.observe(first_token - got_slot)

    def _params(self, scope: Scope) -> tuple[float, float, int]:
        ttft, itl, fail_after = self.cfg.ttft, self.cfg.itl, self.cfg.fail_after
        if (v := _int_header(scope, b"x-mock-ttft-ms")) is not None:
            ttft = v / 1000
        if (v := _int_header(scope, b"x-mock-itl-ms")) is not None:
            itl = v / 1000
        if (v := _int_header(scope, b"x-mock-fail-after")) is not None:
            fail_after = v
        return ttft, itl, fail_after

    def _models(self) -> dict[str, Any]:
        return {
            "object": "list",
            "data": [{"id": self.cfg.model, "object": "model", "owned_by": "adaptiveserve-mock"}],
        }

    def _metrics(self) -> str:
        """Request counters in Prometheus text format, plus the vLLM metrics
        that the benchmark scripts and the dashboard read from real replicas."""
        st = self.stats()
        lines = ["# TYPE mock_requests_total counter"]
        for outcome in ("started", "completed", "cancelled", "failed"):
            lines.append(f'mock_requests_total{{outcome="{outcome}"}} {getattr(st, outcome)}')
        model = self.cfg.model.replace("\\", r"\\").replace('"', r"\"").replace("\n", r"\n")
        labels = f'engine="0",model_name="{model}"'
        lines += [
            "# TYPE process_start_time_seconds gauge",
            f"process_start_time_seconds {self._start_time}",
            "# TYPE vllm:num_requests_running gauge",
            f"vllm:num_requests_running{{{labels}}} {self._queue.running}",
            "# TYPE vllm:num_requests_waiting gauge",
            f"vllm:num_requests_waiting{{{labels}}} {self._queue.waiting}",
            "# TYPE vllm:prefix_cache_queries_total counter",
            f"vllm:prefix_cache_queries_total{{{labels}}} {self.cache.queried_tokens}",
            "# TYPE vllm:prefix_cache_hits_total counter",
            f"vllm:prefix_cache_hits_total{{{labels}}} {self.cache.hit_tokens}",
        ]
        for histogram in (self._queue_time, self._prefill_time, self._token_time):
            lines += histogram.lines(labels)
        return "\n".join(lines) + "\n"


def _prompt(req: dict[str, Any]) -> bytes:
    """The part of the request a prefix cache would see."""
    prompt = req.get("prompt", req.get("messages", ""))
    return (prompt if isinstance(prompt, str) else json.dumps(prompt)).encode()


def _reports_reuse(req: dict[str, Any]) -> bool:
    xargs = req.get("vllm_xargs")
    return isinstance(xargs, dict) and xargs.get("kv_cache_report_mode") == "full"


# --- ASGI helpers


async def _read_body(receive: Receive) -> bytes:
    chunks, size = [], 0
    while True:
        msg = await receive()
        if msg["type"] == "http.disconnect":
            raise _ClientGone
        body = msg.get("body", b"")
        size += len(body)
        if size > MAX_BODY_BYTES:
            raise ValueError("body too large")
        chunks.append(body)
        if not msg.get("more_body", False):
            return b"".join(chunks)


async def _wait_disconnect(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


async def _respond(send: Send, status: int, body: bytes, content_type: bytes | None = None) -> None:
    headers = [(b"content-length", str(len(body)).encode())]
    if content_type:
        headers.append((b"content-type", content_type))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


async def _respond_json(send: Send, status: int, obj: Any) -> None:
    await _respond(send, status, _dumps(obj) + b"\n", b"application/json")


async def _send_event(send: Send, obj: Any) -> None:
    await send({"type": "http.response.body", "body": b"data: " + _dumps(obj) + b"\n\n", "more_body": True})


def _header(scope: Scope, name: bytes) -> str:
    for k, v in scope["headers"]:
        if k == name:
            return v.decode("latin-1")
    return ""


def _int_header(scope: Scope, name: bytes) -> int | None:
    try:
        v = int(_header(scope, name))
    except ValueError:
        return None
    return v if v >= 0 else None


def _dumps(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode()


# --- OpenAI-shaped payloads


def _token(i: int) -> str:
    return f" tok{i}"


def _object(chat: bool, stream: bool) -> str:
    if chat:
        return "chat.completion.chunk" if stream else "chat.completion"
    return "text_completion"


def _usage(prompt_tokens: int, uncached: int, n: int) -> dict[str, Any]:
    """As vLLM reports it with --enable-prompt-tokens-details."""
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": n,
        "total_tokens": prompt_tokens + n,
        "prompt_tokens_details": {"cached_tokens": prompt_tokens - uncached},
    }


def _chunk(mock_id: str, model: str, chat: bool, i: int, finish: str | None) -> dict[str, Any]:
    choice: dict[str, Any] = {"index": 0, "finish_reason": finish}
    if chat:
        choice["delta"] = {"content": _token(i)}
    else:
        choice["text"] = _token(i)
        choice["logprobs"] = None
    return {
        "id": mock_id,
        "object": _object(chat, True),
        "created": int(time.time()),
        "model": model,
        "choices": [choice],
    }


def _usage_chunk(mock_id: str, model: str, chat: bool, usage: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": mock_id,
        "object": _object(chat, True),
        "created": int(time.time()),
        "model": model,
        "choices": [],
        "usage": usage,
    }


def _full_response(mock_id: str, model: str, chat: bool, n: int, usage: dict[str, Any]) -> dict[str, Any]:
    text = "".join(_token(i) for i in range(n))
    choice: dict[str, Any] = {"index": 0, "finish_reason": "length"}
    if chat:
        choice["message"] = {"role": "assistant", "content": text}
    else:
        choice["text"] = text
        choice["logprobs"] = None
    return {
        "id": mock_id,
        "object": _object(chat, False),
        "created": int(time.time()),
        "model": model,
        "choices": [choice],
        "usage": usage,
    }
