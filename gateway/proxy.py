"""Streaming reverse proxy between clients and OpenAI-compatible inference
workers (vLLM, or the CPU mock worker).

It is a hand-written ASGI copy loop rather than a framework or proxy library
because later weeks need hooks at four points: worker picked, first byte,
stream end and failure (docs/decisions/0002-hand-rolled-copy-loop.md).

Timeout model (docs/decisions/0003-streaming-timeouts.md):
  - no whole-response timeout anywhere: uvicorn has none, and httpx is always
    given an explicit Timeout (its 5 s default would kill streams in prefill);
  - a request cap (default 10 min) around the upstream exchange;
  - an upstream idle timer (default 60 s): httpx's read timeout applies to
    each socket read, so it restarts on the headers and on every chunk;
  - a per-write deadline (default 10 s) so a stalled client cannot pin a
    worker slot forever.

A request whose worker fails before the client has been sent a status line gets
one more attempt, on another worker (_open). After the status line a failure can
only cut the stream.

Everything runs on one event loop. A hook or helper that blocks stalls every
stream at once, so hooks must be fast and must never do I/O.
"""

from __future__ import annotations

import asyncio
import http
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, Collection, MutableMapping
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, Protocol

import httpx

from gateway.cost import Score, Work
from gateway.kvindex import Prompt

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]


@dataclass(frozen=True)
class Worker:
    """One upstream inference server."""

    id: str
    url: httpx.URL


@dataclass(frozen=True)
class RouteCandidateEvidence:
    worker: str
    matched_bytes: int
    in_flight: int
    prefill_tokens: int
    decode_tokens: int
    queue: float


@dataclass(frozen=True)
class RouteEvidence:
    candidates: tuple[RouteCandidateEvidence, ...]
    affinity_only: str
    gap8: str
    least_request: str


@dataclass(frozen=True)
class Selection:
    """The worker a Picker chose and what it knew when choosing. All but the
    worker, the prompt and the generation go to the request log."""

    worker: Worker
    in_flight_at_selection: int | None = None  # its load just before reserving this request
    # Set by a picker with a prefix index. prompt_bytes is 0 for a request
    # whose prompt the index cannot read.
    prompt_bytes: int | None = None
    prefix_matched_bytes: int | None = None
    route_reason: str | None = None
    # Set by a picker that keeps a work ledger: the work reserved on the
    # worker, released from here so exactly that much is freed.
    work: Work | None = None
    score: Score | None = None  # set by cost-aware routing: the winner's score
    # Set by a picker with shadow views: for each, what it said the worker had
    # of the prompt, and which worker it would have been sent to (None: rejected).
    shadow: dict[str, dict[str, Any]] | None = None
    route_evidence: RouteEvidence | None = None  # opt-in, two-replica benchmark
    # Set by a picker with a prefix index, which gets it back on release.
    # Never log it: its block keys are derived from the prompt's text. The
    # text itself is left out: the request body already has it.
    prompt: Prompt | None = field(default=None, repr=False)
    generation: int = 0  # the worker's engine process when the prompt was recorded


@dataclass(frozen=True)
class Rejected:
    """What pick() returns when a worker is up but none has room."""


class Picker(Protocol):
    """Chooses a worker for a request: StaticPicker, or gateway.router.Router
    (round-robin, least-request, prefix-aware, cost-aware). Reading the
    prompt and max_tokens is why the already-read body is passed in. All methods run on the event
    loop, so they must be fast and must not block or await.

    pick() returns the selection, None if no worker is available, or Rejected
    if they are full, which reserves nothing. A picker that tracks load
    reserves the worker inside pick(), as its last step: if pick() raises,
    the proxy answers 503 and calls neither method below. On a retry, exclude
    holds the ID of the worker that failed.

    A request can have two attempts, each with a pick() of its own. For every
    attempt whose pick() returned a worker (rs.worker is set), the proxy calls
    each of these exactly once, in this order. Neither may raise.

    release() frees the worker's slot. It runs when the worker is done with
    the request and before the client can see the end of the response: a
    client may send its next request the moment it does, and that pick must
    not count this one. rs.outcome may still be unset.

    record() counts how the attempt ended: outcome if the request then went on
    to another worker, else rs.outcome. For the last attempt it runs last,
    because the final write to the client can still fail.

    refused() may be called at any time in between: nothing listens at the
    worker's address, so it should get no more requests."""

    def pick(
        self, scope: Scope, body: bytes, exclude: Collection[str] = frozenset()
    ) -> Selection | Rejected | None: ...

    def release(self, rs: RequestState) -> None: ...

    def record(self, rs: RequestState, outcome: Outcome | None = None) -> None: ...

    def refused(self, worker: Worker) -> None: ...


@dataclass(frozen=True)
class StaticPicker:
    """Always returns the same worker. Tracks nothing, so the rest are no-ops."""

    worker: Worker

    def pick(self, scope: Scope, body: bytes, exclude: Collection[str] = frozenset()) -> Selection | None:
        return None if self.worker.id in exclude else Selection(self.worker)

    def release(self, rs: RequestState) -> None:
        pass

    def record(self, rs: RequestState, outcome: Outcome | None = None) -> None:
        pass

    def refused(self, worker: Worker) -> None:
        pass


class Outcome(StrEnum):
    """How a proxied request ended. Logged on every request; later the metrics label."""

    OK = "ok"
    # The upstream answered with an HTTP error, relayed to the client as is.
    # 4xx is usually the request's fault; 5xx is the worker's.
    UPSTREAM_4XX = "upstream_4xx"
    UPSTREAM_5XX = "upstream_5xx"
    BAD_REQUEST = "bad_request"
    NO_WORKER = "no_worker"
    REJECTED = "rejected"  # the workers are up, but full: the client should slow down
    CLIENT_CANCELLED = "client_cancelled"
    UPSTREAM_ERROR = "upstream_error"  # transport failure: connect error, reset, protocol error
    UPSTREAM_IDLE = "upstream_idle_timeout"
    REQUEST_TIMEOUT = "request_timeout"
    CLIENT_WRITE = "client_write_error"
    CANCELLED = "cancelled"  # the request task itself was cancelled (server shutdown)
    INTERNAL_ERROR = "internal_error"  # an unexpected exception: a bug


@dataclass
class RequestState:
    """Passed to hooks and logged when the request finishes. Times are
    time.monotonic() seconds, except routed_at and released_at."""

    id: str
    method: str
    path: str
    start: float
    # The current attempt's worker. None before the first pick, and when the
    # first worker failed and no second one could be asked.
    worker: Worker | None = None
    attempts: int = 0  # workers it was sent to
    first_worker: Worker | None = None  # the one that failed, once there has been a retry
    first_byte_at: float | None = None  # None if no body byte was ever relayed
    bytes: int = 0
    status: int = 0  # status sent to the client (0 if none was sent)
    outcome: Outcome | None = None
    # True when a failure happened after the status line was sent: the client
    # sees a stream cut off mid-body, without its final `data: [DONE]`.
    truncated: bool = False
    err: BaseException | None = None
    selection: Selection | None = None
    routing_duration_ms: float | None = None  # both picks, if there were two
    slot_held: bool = False  # picked a worker whose slot is not released yet
    # When this attempt's worker was picked and when its slot was freed, in Unix seconds:
    # benchmarks compare them with times that other processes recorded.
    routed_at: float | None = None
    released_at: float | None = None


Hook = Callable[[RequestState], None]


@dataclass
class Hooks:
    """Optional callbacks. They run on the event loop, so they must be fast and
    must not block or await anything.

    Lifecycle contract (enforced by tests/unit/test_proxy.py::test_request_lifecycle):
      - worker_picked runs once per attempt, so at most twice. On a retry
        rs.first_worker is already set.
      - stream_end runs exactly once per request, last: after every task and
        upstream response the request opened has finished, after
        Picker.release(), and with rs.outcome set. Hooks are for
        instrumentation; worker reservations are the picker's job.
      - failure runs when the proxy itself ends a request early (bad request,
        no worker, timeouts, transport errors, client gone). It does not run
        for an HTTP error the worker sent (relayed as is; see rs.outcome), a
        server shutdown or a bug.
    """

    worker_picked: Hook | None = None
    first_byte: Hook | None = None
    stream_end: Hook | None = None
    failure: Hook | None = None


@dataclass
class Config:
    """The proxy's limits. Durations are in seconds."""

    max_body_bytes: int = 8 << 20
    body_timeout: float = 30.0  # reading the request body only
    request_timeout: float = 600.0
    idle_timeout: float = 60.0
    write_timeout: float = 10.0
    dial_timeout: float = 5.0
    retries: int = 1  # more attempts, each on another worker, before the status line


class _BodyTooLarge(Exception):
    pass


class _ClientGone(Exception):
    pass


class _ClientWriteError(Exception):
    """Writing to the client failed or missed its per-write deadline."""


class _NotPlaced(Exception):
    """The gateway itself could not give the request to a worker, although one
    is up. __cause__ is the reason, if it was an error."""

    def __init__(self, status: int, outcome: Outcome) -> None:
        super().__init__(status, outcome)
        self.status, self.outcome = status, outcome


class Proxy:
    """ASGI app that forwards each request to a picked worker and relays the
    response chunk by chunk. Call aclose() on shutdown."""

    def __init__(
        self,
        cfg: Config,
        picker: Picker,
        hooks: Hooks | None = None,
        log: logging.Logger | None = None,
        *,
        policy: str | None = None,
    ) -> None:
        self.policy = policy
        self.cfg = cfg
        self.picker = picker
        self.hooks = hooks or Hooks()
        self.log = log or logging.getLogger("gateway.proxy")
        self.client = httpx.AsyncClient(
            # Never httpx's default (5 s for everything). There is no total
            # timeout in httpx, which is what we want: `read` is per socket read.
            timeout=httpx.Timeout(
                connect=cfg.dial_timeout,
                read=cfg.idle_timeout,
                write=cfg.write_timeout,
                pool=cfg.dial_timeout,
            ),
            # No cap on open connections (as in Go); keep up to 256 idle ones.
            limits=httpx.Limits(
                max_connections=None, max_keepalive_connections=256, keepalive_expiry=_KEEPALIVE_EXPIRY
            ),
            # Workers are local: ignore HTTP(S)_PROXY and .netrc, which
            # clusters often set.
            trust_env=False,
            follow_redirects=False,
            # This one client is shared by every request, and httpx keeps the
            # cookies a response sets and sends them on later requests: one
            # client's session cookie would reach the worker on another
            # client's request. A jar that refuses every cookie stops that;
            # Cookie and Set-Cookie headers still pass through untouched.
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
        )
        # Drop httpx's default headers (Accept-Encoding: gzip, User-Agent, ...)
        # so the upstream sees exactly the client's headers and never
        # compresses a response we did not ask to compress.
        for name in list(self.client.headers.keys()):
            del self.client.headers[name]
        self._requests: set[asyncio.Task[Any]] = set()  # tasks running __call__

    async def aclose(self) -> None:
        """Closes the upstream pool, after the requests still running have ended.

        At shutdown, uvicorn cancels the requests that outlive its grace
        period, runs the lifespan shutdown (which calls this) and then exits
        without waiting for those requests to unwind. Waiting here is what lets
        them close their upstream responses and run stream_end (and log)."""
        if self._requests:
            await asyncio.wait(set(self._requests), timeout=_DRAIN_TIMEOUT)
        await self.client.aclose()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        rs = RequestState(
            id=_request_id(scope),
            method=scope["method"],
            path=scope["path"],
            start=time.monotonic(),
        )
        task = asyncio.current_task()
        if task is not None:
            self._requests.add(task)
        try:
            await self._serve(scope, receive, send, rs)
        except asyncio.CancelledError as e:
            self._end_unexpectedly(rs, Outcome.CANCELLED, e)
            raise
        except Exception as e:
            self._end_unexpectedly(rs, Outcome.INTERNAL_ERROR, e)
            raise
        finally:
            self._finish(rs)
            self._requests.discard(task)

    async def _serve(self, scope: Scope, receive: Receive, send: Send, rs: RequestState) -> None:
        # The body is read into memory on purpose: the prefix index hashes the
        # prompt, and a retry sends the same body to another worker.
        try:
            async with asyncio.timeout(self.cfg.body_timeout):
                body = await _read_body(receive, self.cfg.max_body_bytes)
        except _BodyTooLarge as e:
            await self._fail(send, rs, 413, Outcome.BAD_REQUEST, e)
            return
        except TimeoutError as e:
            await self._fail(send, rs, 408, Outcome.BAD_REQUEST, e)
            return
        except _ClientGone as e:
            self._mark(rs, Outcome.CLIENT_CANCELLED, e)
            return

        try:
            selection = self._pick(scope, body, rs)
        except _NotPlaced as e:
            await self._fail(send, rs, e.status, e.outcome, e.__cause__)
            return
        if selection is None:
            await self._fail(send, rs, 503, Outcome.NO_WORKER, None)
            return
        self._begin_attempt(rs, selection)

        # Race the relay against the client going away. uvicorn's send() is a
        # silent no-op after a disconnect, so a watcher is the only reliable
        # signal. Cancelling the relay closes the upstream response, which
        # closes the connection, which makes the worker stop generating.
        #
        # The TaskGroup owns both tasks: it does not exit until both have
        # finished, even when this request task is itself cancelled (uvicorn
        # does that at shutdown). It then re-raises the CancelledError. So
        # stream_end, in __call__, always runs after the upstream cleanup.
        async with asyncio.TaskGroup() as tg:
            relay = tg.create_task(self._relay(scope, send, body, rs))
            watcher = tg.create_task(_wait_disconnect(receive))
            # Whichever finishes first stops the other.
            relay.add_done_callback(lambda _: watcher.cancel())
            watcher.add_done_callback(lambda _: relay.cancel())
        if relay.cancelled():
            self._mark(rs, Outcome.CLIENT_CANCELLED, _ClientGone("client disconnected"))

    def _pick(
        self, scope: Scope, body: bytes, rs: RequestState, exclude: Collection[str] = frozenset()
    ) -> Selection | None:
        """Asks the picker for a worker, which it reserves. The caller must
        begin an attempt with it, or nothing would release it. None if no
        worker is up."""
        start = time.perf_counter_ns()
        try:
            picked = self.picker.pick(scope, body, exclude)
        except Exception as e:  # a broken picker fails this request, not the gateway
            # Not NO_WORKER: a bug in the policy must not read as "every worker is down".
            raise _NotPlaced(503, Outcome.INTERNAL_ERROR) from e
        finally:
            rs.routing_duration_ms = (rs.routing_duration_ms or 0.0) + (time.perf_counter_ns() - start) / 1_000_000
        if isinstance(picked, Rejected):
            raise _NotPlaced(429, Outcome.REJECTED)
        return picked

    def _begin_attempt(self, rs: RequestState, selection: Selection) -> None:
        rs.routed_at = time.time()
        rs.worker, rs.selection, rs.slot_held = selection.worker, selection, True
        rs.attempts += 1
        if self.hooks.worker_picked:
            self.hooks.worker_picked(rs)

    def _give_up_attempt(self, rs: RequestState, outcome: Outcome) -> None:
        """Ends the first attempt while the request goes on: its worker gets
        its slot back and the blame, and the request forgets that worker."""
        self._release(rs)
        self.picker.record(rs, outcome)
        rs.first_worker, rs.worker, rs.selection = rs.worker, None, None

    async def _open(self, scope: Scope, body: bytes, rs: RequestState) -> httpx.Response:
        """Sends the request to its worker and returns the response, of which
        only the headers have arrived. Until then the client has seen nothing,
        so a worker that fails here is replaced by another one, if there is
        one: that is the only place where a retry is safe.

        A 503 counts as a failure. vLLM sends it when its queue is full, before
        it starts, so that another instance can be asked. Any other status is
        the worker's answer: even a 500 may be the request's own fault. After a
        timeout there is no retry either, because the client has waited long
        enough."""
        while True:
            assert rs.worker is not None
            resp: httpx.Response | None = None
            error: httpx.HTTPError | None = None
            try:
                req = self.client.build_request(
                    scope["method"],
                    _target_url(rs.worker.url, scope),
                    headers=_upstream_headers(scope, rs.id),
                    content=body,
                )
                resp = await self.client.send(req, stream=True)
            except _WORTH_A_RETRY as e:
                if _refused(e):
                    self.picker.refused(rs.worker)
                error = e
            if resp is not None and resp.status_code != 503:
                return resp
            # Outside the except block, or a second failure would carry the
            # first one as its context, and _refused() would blame the wrong worker.
            try:
                again = self._try_elsewhere(scope, body, rs, Outcome.UPSTREAM_ERROR if error else Outcome.UPSTREAM_5XX)
            except _NotPlaced:
                if resp is not None:
                    await resp.aclose()
                raise
            if again:
                if resp is not None:
                    await resp.aclose()
            elif error is not None:
                raise error
            else:
                assert resp is not None
                return resp

    def _try_elsewhere(self, scope: Scope, body: bytes, rs: RequestState, outcome: Outcome) -> bool:
        """Moves the request to another worker after its first one failed with
        this outcome. False if that was its last attempt or no other worker is
        up: the client then gets the failure as it is. Nothing here awaits, so
        a request that is cancelled holds either the old slot or the new one."""
        if rs.attempts > self.cfg.retries:
            return False
        assert rs.worker is not None
        try:
            selection = self._pick(scope, body, rs, exclude=(rs.worker.id,))
        except _NotPlaced:
            self._give_up_attempt(rs, outcome)
            raise
        if selection is None:
            return False
        self._give_up_attempt(rs, outcome)
        self._begin_attempt(rs, selection)
        return True

    async def _relay(self, scope: Scope, send: Send, body: bytes, rs: RequestState) -> None:
        # One cap for both attempts: a retry must not double the longest wait.
        cap = asyncio.timeout(self.cfg.request_timeout)
        try:
            async with cap:
                resp = await self._open(scope, body, rs)
                assert rs.worker is not None
                try:
                    rs.status = resp.status_code
                    await self._send(
                        send,
                        {
                            "type": "http.response.start",
                            "status": resp.status_code,
                            "headers": _response_headers(resp.headers.raw, rs.id, rs.worker.id),
                        },
                    )
                    # aiter_raw: bytes exactly as the worker sent them, never
                    # decompressed or re-chunked.
                    chunks = 0
                    async for chunk in resp.aiter_raw():
                        if not chunk:
                            continue
                        if rs.first_byte_at is None:
                            rs.first_byte_at = time.monotonic()
                            if self.hooks.first_byte:
                                self.hooks.first_byte(rs)
                        await self._send(send, {"type": "http.response.body", "body": chunk, "more_body": True})
                        rs.bytes += len(chunk)
                        chunks += 1
                        if chunks % _YIELD_EVERY_CHUNKS == 0:
                            await asyncio.sleep(0)  # let other streams run; see _YIELD_EVERY_CHUNKS
                    self._release(rs)  # the worker is done; see Picker.release
                    await self._send(send, {"type": "http.response.body", "body": b"", "more_body": False})
                    rs.outcome = _relayed_outcome(resp.status_code)
                finally:
                    await resp.aclose()
        except _NotPlaced as e:
            await self._fail(send, rs, e.status, e.outcome, e.__cause__)
        except _ClientWriteError as e:
            self._truncate(rs, Outcome.CLIENT_WRITE, e.__cause__ or e)
        except TimeoutError as e:
            if not cap.expired():
                raise
            await self._fail_or_truncate(send, rs, 504, Outcome.REQUEST_TIMEOUT, e)
        except httpx.ReadTimeout as e:
            await self._fail_or_truncate(send, rs, 504, Outcome.UPSTREAM_IDLE, e)
        except httpx.HTTPError as e:  # connect errors, protocol errors, resets
            await self._fail_or_truncate(send, rs, 502, Outcome.UPSTREAM_ERROR, e)

    async def _send(self, send: Send, message: Message) -> None:
        """send() with the per-write deadline. uvicorn's flow control makes
        send() wait while the client is not reading."""
        try:
            async with asyncio.timeout(self.cfg.write_timeout):
                await send(message)
        except (TimeoutError, OSError) as e:
            raise _ClientWriteError(str(e) or type(e).__name__) from e

    async def _fail_or_truncate(
        self, send: Send, rs: RequestState, status: int, outcome: Outcome, err: BaseException
    ) -> None:
        if rs.status == 0:
            await self._fail(send, rs, status, outcome, err)
        else:
            self._truncate(rs, outcome, err)

    async def _fail(
        self, send: Send, rs: RequestState, status: int, outcome: Outcome, err: BaseException | None
    ) -> None:
        """Handles errors before any status line was sent to the client. The
        upstream exchange, if there was one, is already closed, and there is no
        other worker to try."""
        self._release(rs)
        rs.outcome, rs.err, rs.status = outcome, err, status
        text = f"{http.HTTPStatus(status).phrase}\n".encode()
        headers = [
            (b"content-type", b"text/plain; charset=utf-8"),
            (b"x-content-type-options", b"nosniff"),
            (b"content-length", str(len(text)).encode()),
            (b"x-request-id", rs.id.encode()),
        ]
        if status == 429:
            headers.append((b"retry-after", _RETRY_AFTER))
        try:
            await self._send(send, {"type": "http.response.start", "status": status, "headers": headers})
            await self._send(send, {"type": "http.response.body", "body": text, "more_body": False})
        except _ClientWriteError:
            pass  # the client is gone; the outcome above still stands
        if self.hooks.failure:
            self.hooks.failure(rs)

    def _truncate(self, rs: RequestState, outcome: Outcome, err: BaseException) -> None:
        """Handles errors after the status line was sent. The only thing left is
        to stop: returning without the final body message makes uvicorn close
        the socket, so the client sees an incomplete body and no `[DONE]`.
        Never retry here; bytes have already reached the client."""
        rs.outcome, rs.err, rs.truncated = outcome, err, True
        if self.hooks.failure:
            self.hooks.failure(rs)

    def _mark(self, rs: RequestState, outcome: Outcome, err: BaseException) -> None:
        """Records a client-side end (nothing more can be sent)."""
        rs.outcome, rs.err = outcome, err
        rs.truncated = rs.status != 0
        if self.hooks.failure:
            self.hooks.failure(rs)

    def _end_unexpectedly(self, rs: RequestState, outcome: Outcome, err: BaseException) -> None:
        """Records why a request was cut short by something other than the
        client or the worker, unless it had already ended (e.g. it completed
        just before the server cancelled it)."""
        if rs.outcome is None:
            rs.outcome, rs.err = outcome, err
            rs.truncated = rs.status != 0

    def _release(self, rs: RequestState) -> None:
        """Frees the worker's slot, once, however many paths lead here."""
        if rs.slot_held:
            rs.slot_held = False
            self.picker.release(rs)
            rs.released_at = time.time()

    def _finish(self, rs: RequestState) -> None:
        # First, so the slot is freed and the outcome counted even if a hook
        # misbehaves. It runs in __call__'s finally, after the TaskGroup in
        # _serve has closed the relay, the watcher and the upstream response.
        # Requests that were cut short still hold their slot here.
        self._release(rs)
        if rs.worker is not None:
            self.picker.record(rs)
        if self.hooks.stream_end:
            self.hooks.stream_end(rs)
        now = time.monotonic()
        fields: dict[str, Any] = {
            "request_id": rs.id,
            "method": rs.method,
            "path": rs.path,
            "status": rs.status,
            "outcome": str(rs.outcome or ""),
            "truncated": rs.truncated,
            "bytes": rs.bytes,
            "duration_ms": _ms(rs.start, now),
        }
        if self.policy is not None:
            fields["policy"] = self.policy
        if rs.worker is not None:
            fields["worker"] = rs.worker.id
            # Not rounded: they order events that are microseconds apart.
            fields["routed_at"], fields["released_at"] = rs.routed_at, rs.released_at
        if rs.attempts:
            fields["attempts"] = rs.attempts
        if rs.first_worker is not None:
            fields["first_worker"] = rs.first_worker.id
        if rs.selection is not None:
            for name in ("in_flight_at_selection", "prompt_bytes", "prefix_matched_bytes", "route_reason", "shadow"):
                if (value := getattr(rs.selection, name)) is not None:
                    fields[name] = value
            if (work := rs.selection.work) is not None:
                fields["est_prefill_tokens"] = work.prefill_tokens
                fields["est_decode_tokens"] = work.decode_tokens
            if rs.selection.route_evidence is not None:
                fields["route_evidence"] = asdict(rs.selection.route_evidence)
            if (score := rs.selection.score) is not None:
                fields["cost_queue"] = round(score.queue, 3)
                fields["cost_prefill"] = round(score.prefill, 3)
        if rs.routing_duration_ms is not None:
            fields["routing_duration_ms"] = rs.routing_duration_ms
        if rs.first_byte_at is not None:
            fields["ttfb_ms"] = _ms(rs.start, rs.first_byte_at)
        # Never log request or response bodies: prompts may be private.
        if rs.err is not None:
            fields["error"] = str(rs.err) or type(rs.err).__name__
            self.log.warning("request finished", extra={"fields": fields})
        else:
            self.log.info("request finished", extra={"fields": fields})


# --- helpers

# How long an idle connection to a worker may be used again. It must be shorter
# than the worker's own limit: uvicorn, which serves vLLM, closes a connection that
# has been idle for 5 s, and a request sent at that moment fails with a 502.
_KEEPALIVE_EXPIRY = 4.0

# Failures that leave the client with nothing seen, so another worker can take
# the request: no connection, or one that broke before the worker's headers.
_WORTH_A_RETRY = (httpx.ConnectTimeout, httpx.NetworkError, httpx.RemoteProtocolError)

# Seconds, sent with a 429. A replica at its limit frees a slot every 0.1 to 0.4 s
# (Week 4's P2 and P4), so after one second there is room again unless the overload lasts.
_RETRY_AFTER = b"1"

# How long aclose() waits for in-flight requests. Requests it waits for have
# normally been cancelled already, so they end within milliseconds; the bound
# only stops a stuck one from hanging shutdown.
_DRAIN_TIMEOUT = 5.0

# The relay gives the event loop back after this many chunks. Without it, a
# backlog goes out in one task step: a read from the worker takes up to 64 KiB,
# h11 hands over every chunk in it from memory, and uvicorn's send() returns at
# once unless the client pushes back. 64 KiB of small SSE events is ~400 chunks:
# ~20 ms with the loop held in production (~160 ms in the debug-mode test
# servers), while no other stream moves. A backlog builds when the relay falls
# behind the worker: a client or network that stalls and then catches up, or a
# worker that is faster than the relay. The cost is per chunk (~25 us), not per
# byte, and bytes per step are already capped by the read size, so the bound is
# a count. 32 chunks is ~1 ms, far below a ~20 ms decode step and the 100 ms
# test guard; the extra loop turns did not change CPU per chunk measurably.
_YIELD_EVERY_CHUNKS = 32


def _relayed_outcome(status: int) -> Outcome:
    """Outcome of a response relayed in full. A complete 4xx/5xx is a working
    transport but a failed request: a health check (Week 5) should count 5xx
    against the worker, never 4xx."""
    if status >= 500:
        return Outcome.UPSTREAM_5XX
    if status >= 400:
        return Outcome.UPSTREAM_4XX
    return Outcome.OK


def _refused(err: BaseException | None) -> bool:
    """Whether a request failed because nothing listens at the worker's
    address. ConnectError alone does not say so: httpx also raises it when this
    process has no file descriptors left, and taking that for a dead worker
    would take every worker out. So look for the operating system's own answer
    in the causes. A host name with several addresses gives a group with one
    error per address, and all of them must have refused."""
    if not isinstance(err, httpx.ConnectError):
        return False
    cause: BaseException | None = err
    while cause is not None:
        if isinstance(cause, BaseExceptionGroup):
            return all(isinstance(e, ConnectionRefusedError) for e in cause.exceptions)
        if isinstance(cause, ConnectionRefusedError):
            return True
        cause = cause.__cause__ or cause.__context__
    return False


async def _read_body(receive: Receive, limit: int) -> bytes:
    chunks, size = [], 0
    while True:
        msg = await receive()
        if msg["type"] == "http.disconnect":
            raise _ClientGone("client disconnected while sending the body")
        chunk = msg.get("body", b"")
        size += len(chunk)
        if size > limit:
            raise _BodyTooLarge(f"request body larger than {limit} bytes")
        chunks.append(chunk)
        if not msg.get("more_body", False):
            return b"".join(chunks)


async def _wait_disconnect(receive: Receive) -> None:
    """Returns when the client disconnects. Only call it after the body has
    been fully read, or it would consume body messages."""
    while (await receive())["type"] != "http.disconnect":
        pass


def _ms(start: float, end: float) -> float:
    return round((end - start) * 1000, 3)


def _target_url(base: httpx.URL, scope: Scope) -> httpx.URL:
    """Joins the worker's base path with the request's (still percent-encoded) path and query."""
    base_path = base.raw_path.partition(b"?")[0].rstrip(b"/")
    path = scope.get("raw_path") or scope["path"].encode()
    query = scope.get("query_string", b"")
    return base.copy_with(raw_path=base_path + path + (b"?" + query if query else b""))


def _request_id(scope: Scope) -> str:
    """Keeps a sane client-supplied X-Request-ID, else makes one."""
    for name, value in scope["headers"]:
        if name == b"x-request-id":
            if 0 < len(value) <= 128 and all(0x21 <= c <= 0x7E for c in value):
                return value.decode("ascii")
            break
    return secrets.token_hex(12)


_HOP_BY_HOP = {
    b"connection",
    b"proxy-connection",
    b"keep-alive",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"te",
    b"trailer",
    b"transfer-encoding",
    b"upgrade",
}


def _strip_hop_by_hop(headers: list[tuple[bytes, bytes]], extra: set[bytes]) -> list[tuple[bytes, bytes]]:
    drop = _HOP_BY_HOP | extra
    for name, value in headers:
        if name.lower() == b"connection":
            drop |= {t.strip().lower() for t in value.split(b",") if t.strip()}
    return [(n, v) for n, v in headers if n.lower() not in drop]


def _upstream_headers(scope: Scope, request_id: str) -> list[tuple[bytes, bytes]]:
    # ASGI keeps Host and Content-Length in the header list (Go did not):
    # httpx sets both for the upstream request.
    headers = _strip_hop_by_hop(list(scope["headers"]), {b"host", b"content-length", b"x-request-id"})
    headers.append((b"x-request-id", request_id.encode()))
    return headers


def _response_headers(raw: list[tuple[bytes, bytes]], request_id: str, worker_id: str) -> list[tuple[bytes, bytes]]:
    headers = _strip_hop_by_hop(list(raw), {b"x-request-id", b"x-worker-id"})
    headers += [(b"x-request-id", request_id.encode()), (b"x-worker-id", worker_id.encode())]
    return headers


__all__ = [
    "Config",
    "Hooks",
    "Outcome",
    "Picker",
    "Proxy",
    "Rejected",
    "RequestState",
    "StaticPicker",
    "Worker",
]
