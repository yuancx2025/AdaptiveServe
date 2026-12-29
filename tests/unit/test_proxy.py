from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from itertools import count
from typing import Any

import httpx
import pytest
import uvicorn

from gateway.app import build_app
from gateway.cost import Work
from gateway.metrics import Metrics
from gateway.proxy import (
    _KEEPALIVE_EXPIRY,
    _YIELD_EVERY_CHUNKS,
    Config,
    Hooks,
    Outcome,
    Proxy,
    RequestState,
    StaticPicker,
    Worker,
    _refused,
    _target_url,
)
from gateway.registry import Registry
from gateway.router import Router
from mockworker import Config as MockConfig
from mockworker import Server as MockServer
from tests.conftest import ChunksPerStep
from tests.unit.test_metrics import scrape


class Recorder:
    """Collects RequestStates from the stream_end hook. The hook runs on the
    server thread after the client may already have its response, so tests wait."""

    def __init__(self) -> None:
        self.ended: list[RequestState] = []
        self._event = threading.Event()

    def add(self, rs: RequestState) -> None:
        self.ended.append(rs)
        self._event.set()

    def wait_first(self) -> RequestState:
        assert self._event.wait(2), "stream_end hook was not called"
        return self.ended[0]


def gateway(serve, upstream: str, mutate: Callable[[Config], None] | None = None) -> tuple[str, Recorder]:
    cfg = Config()
    if mutate:
        mutate(cfg)
    rec = Recorder()
    proxy = Proxy(cfg, StaticPicker(Worker("w0", httpx.URL(upstream))), Hooks(stream_end=rec.add))
    return serve(build_app(proxy)), rec


async def not_found(scope: dict[str, Any], receive, send) -> None:
    if scope["type"] != "http":
        return
    await send({"type": "http.response.start", "status": 404, "headers": []})
    await send({"type": "http.response.body", "body": b""})


def answers(status: int):
    """A worker that answers every request with this status, and with a body only if it is an error."""

    async def app(scope: dict[str, Any], receive, send) -> None:
        if scope["type"] != "http":
            return
        await read_all(receive)
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"no" if status >= 400 else b""})

    return app


async def read_all(receive) -> bytes:
    body = b""
    while True:
        msg = await receive()
        body += msg.get("body", b"")
        if not msg.get("more_body"):
            return body


def test_body_too_large(serve) -> None:
    gw, _ = gateway(serve, serve(not_found, lifespan="off"), lambda c: setattr(c, "max_body_bytes", 10))
    r = httpx.post(gw + "/v1/completions", content=b"x" * 100, trust_env=False)
    assert r.status_code == 413


def test_forwards_path_query_body_and_request_id(serve) -> None:
    seen: dict[str, Any] = {}

    async def upstream(scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        headers = dict(scope["headers"])
        seen.update(path=scope["path"], query=scope["query_string"], id=headers.get(b"x-request-id"))
        seen.update(hop=headers.get(b"x-hop"), body=await read_all(receive))
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"ok":true}'})

    gw, ended = gateway(serve, serve(upstream, lifespan="off"))
    r = httpx.post(
        gw + "/v1/completions?x=1",
        content=b'{"prompt":"hi"}',
        headers={"X-Request-ID": "abc-123", "Connection": "X-Hop", "X-Hop": "should-be-removed"},
        trust_env=False,
    )

    assert (seen["path"], seen["query"], seen["body"]) == ("/v1/completions", b"x=1", b'{"prompt":"hi"}')
    assert seen["id"] == b"abc-123" and r.headers["x-request-id"] == "abc-123"
    assert seen["hop"] is None, "header named in Connection was forwarded"
    assert r.content == b'{"ok":true}' and r.headers["x-worker-id"] == "w0"
    assert ended.wait_first().outcome is Outcome.OK


def test_adds_no_headers_of_its_own(serve) -> None:
    """httpx's defaults (Accept-Encoding: gzip, User-Agent) must not reach the
    worker: a compressed SSE stream would break per-token flushing."""
    seen: dict[bytes, bytes] = {}

    async def upstream(scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        seen.update(dict(scope["headers"]))
        await read_all(receive)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    gw, _ = gateway(serve, serve(upstream, lifespan="off"))
    with httpx.Client(trust_env=False) as c:
        for name in list(c.headers.keys()):
            del c.headers[name]  # a bare client: no Accept-Encoding, no User-Agent
        assert c.post(gw + "/v1/completions", content=b"{}").status_code == 200
    assert b"accept-encoding" not in seen and b"user-agent" not in seen, seen


def test_idle_connections_are_dropped_before_the_worker_closes_them() -> None:
    """Otherwise a request can go out on a connection the worker is just
    closing. Reusing one after 5.0 s of idleness failed 42 of 1,200 times."""
    worker = uvicorn.Config(not_found).timeout_keep_alive
    proxy = Proxy(Config(), StaticPicker(Worker("w0", httpx.URL("http://w"))))
    assert proxy.client._transport._pool._keepalive_expiry == _KEEPALIVE_EXPIRY < worker


def test_upstream_down_is_502(serve) -> None:
    gw, ended = gateway(serve, "http://127.0.0.1:1")  # nothing listens on port 1
    r = httpx.post(gw + "/v1/completions", content=b"{}", trust_env=False)
    assert r.status_code == 502
    assert ended.wait_first().outcome is Outcome.UPSTREAM_ERROR


def connect_error(*addresses: BaseException) -> httpx.ConnectError:
    """What httpx raises when connecting to each of a host's addresses failed."""
    cause = addresses[0] if len(addresses) == 1 else ExceptionGroup("multiple connection attempts failed", addresses)
    try:
        try:
            raise OSError("All connection attempts failed") from cause
        except OSError as e:
            raise httpx.ConnectError("All connection attempts failed") from e
    except httpx.ConnectError as e:
        return e


REFUSED, NO_FILES = ConnectionRefusedError(111, "refused"), OSError(24, "Too many open files")


@pytest.mark.parametrize(
    ("err", "want"),
    [
        (connect_error(REFUSED), True),
        (connect_error(REFUSED, REFUSED), True),  # localhost is often two addresses
        (connect_error(NO_FILES), False),  # the gateway's own fault: the worker may be fine
        (connect_error(REFUSED, NO_FILES), False),
        (httpx.ConnectError("Name or service not known"), False),
        (httpx.ConnectTimeout("slow"), False),
        (httpx.RemoteProtocolError("Server disconnected"), False),
    ],
)
def test_only_a_refusal_means_that_nothing_listens(err: httpx.HTTPError, want: bool) -> None:
    assert _refused(err) is want


def test_the_operating_systems_refusal_is_recognized() -> None:
    """The cases above are built by hand. This is the real thing."""
    with pytest.raises(httpx.ConnectError) as e:
        asyncio.run(httpx.AsyncClient(trust_env=False).get("http://127.0.0.1:1/"))
    assert _refused(e.value)


def test_request_timeout_before_headers_is_504(serve) -> None:
    async def slow(scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        await read_all(receive)
        # Wait up to 5 s, or until the proxy hangs up.
        try:
            async with asyncio.timeout(5):
                while (await receive())["type"] != "http.disconnect":
                    pass
        except TimeoutError:
            pass

    gw, ended = gateway(serve, serve(slow, lifespan="off"), lambda c: setattr(c, "request_timeout", 0.2))
    r = httpx.post(gw + "/v1/completions", content=b"{}", trust_env=False)
    assert r.status_code == 504
    assert ended.wait_first().outcome is Outcome.REQUEST_TIMEOUT


def test_status_line_is_sent_before_the_first_token(serve) -> None:
    """A streaming client should know it is connected while the worker is still in prefill."""
    mock = serve(MockServer(MockConfig(ttft=0.5, itl=0.001)), lifespan="off")
    gw, _ = gateway(serve, mock)
    body = {"model": "mock", "stream": True, "max_tokens": 1}
    with httpx.Client(trust_env=False) as c:
        start = time.monotonic()
        with c.stream("POST", gw + "/v1/completions", json=body) as r:
            headers_at = time.monotonic() - start
            first = next(line for line in r.iter_lines() if line.startswith("data: "))
            first_at = time.monotonic() - start
    assert r.status_code == 200 and first
    assert headers_at < 0.3, f"status line took {headers_at:.3f}s; it must not wait for the first token"
    assert first_at >= 0.45


@pytest.mark.parametrize(
    ("base", "raw_path", "query", "want"),
    [
        ("http://w:8000/prefix/", b"/v1/completions", b"a=b", "http://w:8000/prefix/v1/completions?a=b"),
        ("http://w:8000", b"/v1/completions", b"", "http://w:8000/v1/completions"),
    ],
)
def test_target_url_joins_base_path(base: str, raw_path: bytes, query: bytes, want: str) -> None:
    scope = {"path": raw_path.decode(), "raw_path": raw_path, "query_string": query}
    assert str(_target_url(httpx.URL(base), scope)) == want


@pytest.mark.parametrize(
    ("status", "outcome"),
    [(400, Outcome.UPSTREAM_4XX), (429, Outcome.UPSTREAM_4XX), (500, Outcome.UPSTREAM_5XX)],
)
def test_upstream_http_status_is_relayed_and_classified(serve, status: int, outcome: Outcome) -> None:
    """An HTTP error from the worker reaches the client untouched, but is not counted as a success."""
    body = b'{"error":"boom"}\n'

    async def upstream(scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        await read_all(receive)
        headers = [(b"content-type", b"application/json")]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    gw, ended = gateway(serve, serve(upstream, lifespan="off"))
    r = httpx.post(gw + "/v1/completions", content=b"{}", trust_env=False)
    assert (r.status_code, r.content) == (status, body)
    rs = ended.wait_first()
    assert (rs.outcome, rs.status, rs.truncated) == (outcome, status, False)


def test_upstream_cookies_do_not_leak_between_clients(serve) -> None:
    """The proxy shares one upstream client. A cookie the worker sets for one
    client must never be sent upstream on another client's request."""
    seen: list[bytes | None] = []

    async def upstream(scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        seen.append(dict(scope["headers"]).get(b"cookie"))
        await read_all(receive)
        headers = [(b"set-cookie", b"session=client-a; Path=/")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"ok"})

    gw, _ = gateway(serve, serve(upstream, lifespan="off"))
    # httpx.post makes a fresh client each time: three unrelated clients.
    a = httpx.post(gw + "/v1/completions", content=b"{}", trust_env=False)
    httpx.post(gw + "/v1/completions", content=b"{}", trust_env=False)
    httpx.post(gw + "/v1/completions", content=b"{}", headers={"Cookie": "mine=c"}, trust_env=False)
    assert a.headers["set-cookie"].startswith("session=client-a"), "Set-Cookie must still reach the client"
    assert seen == [None, None, b"mine=c"]


# --- Request lifecycle
#
# These tests call the Proxy ASGI app directly with a fake client (receive and
# send), in front of a real mock worker over sockets. Going through uvicorn
# would not do: only here can the test own the request task (to cancel it, as
# uvicorn does at shutdown) or make send() hang (a client that stops reading).


@dataclass
class Lifecycle:
    """What one request did, as seen by the hooks and the fake client."""

    ended: list[RequestState] = field(default_factory=list)
    picked: int = 0
    status: int | None = None  # status line the client got
    task_cancelled: bool = False  # CancelledError reached the caller
    crashed: bool = False  # an unexpected exception did
    ended_when_closed: int | None = None  # stream_end calls when aclose() returned (shutdown case)
    # Slots held when the client was handed the end of the response: from here
    # on it can send its next request. None if it never saw the end.
    in_flight_at_end: int | None = None
    reserved_work_at_end: int | None = None  # the same for the work ledger: prefill + decode tokens
    # Snapshot taken inside stream_end:
    pending_tasks: list[str] = field(default_factory=list)
    open_upstream_responses: int = 0


async def _run(
    cfg: Config,
    router: Router,
    metrics: Metrics,
    *,
    body: bytes | None,
    headers: list[tuple[bytes, bytes]],
    disconnect_after: int | None,
    block_send: bool,
    block_end: bool,
    break_send: bool,
    cancel_after_first_chunk: bool,
    disconnect_in: float | None = None,
) -> Lifecycle:
    """One request through the proxy. body=None: the client never finishes
    sending it. disconnect_after: the client hangs up after this many body
    chunks (0: right after the status line), and disconnect_in: after this many
    seconds, whatever it has got. block_send: the client stops
    reading at the first body chunk. block_end: it stops at the final message.
    break_send: the server has a bug, and send() raises at the first body chunk."""
    out = Lifecycle()
    main = asyncio.current_task()
    responses: list[httpx.Response] = []
    counting = metrics.hooks()

    def picked(rs: RequestState) -> None:
        out.picked += 1
        counting.worker_picked(rs)

    def ended(rs: RequestState) -> None:
        out.ended.append(rs)
        this = asyncio.current_task()
        others = [t for t in asyncio.all_tasks() if t is not this and t is not main and not t.done()]
        out.pending_tasks = [t.get_coro().__qualname__ for t in others]
        out.open_upstream_responses = sum(not r.is_closed for r in responses)
        counting.stream_end(rs)

    proxy = Proxy(cfg, router, Hooks(worker_picked=picked, stream_end=ended))
    # The one reach inside: record upstream responses, to check they are
    # closed by the time stream_end runs.
    upstream_send = proxy.client.send

    async def recording_send(request: httpx.Request, **kw: Any) -> httpx.Response:
        resp = await upstream_send(request, **kw)
        responses.append(resp)
        return resp

    proxy.client.send = recording_send  # type: ignore[method-assign]

    gone, first_chunk = asyncio.Event(), asyncio.Event()
    body_sent, chunks = False, 0

    async def receive() -> dict[str, Any]:
        nonlocal body_sent
        if not body_sent:
            if body is None:
                await asyncio.Event().wait()  # never arrives
            body_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(msg: dict[str, Any]) -> None:
        nonlocal chunks
        if msg["type"] == "http.response.start":
            out.status = msg["status"]
            if disconnect_after == 0:
                gone.set()
            return
        if not msg.get("more_body"):
            out.in_flight_at_end = sum(w.in_flight for w in router.registry.states)
            out.reserved_work_at_end = sum(
                w.reserved_prefill_tokens + w.reserved_decode_tokens for w in router.registry.states
            )
            if block_end:
                await asyncio.Event().wait()
        if msg.get("body"):
            chunks += 1
            first_chunk.set()
            if break_send:
                raise RuntimeError("bug in the server")
            if block_send:
                await asyncio.Event().wait()  # never reads again
            if disconnect_after and chunks >= disconnect_after:
                gone.set()

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/completions",
        "raw_path": b"/v1/completions",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), *headers],
    }
    task = asyncio.create_task(proxy(scope, receive, send))
    if disconnect_in is not None:
        asyncio.get_running_loop().call_later(disconnect_in, gone.set)
    try:
        async with asyncio.timeout(5):  # a hang fails the test instead of stalling it
            if cancel_after_first_chunk:
                # What uvicorn does at shutdown: cancel the running request,
                # run the lifespan shutdown (proxy.aclose()) at once, then
                # exit without waiting for the request to unwind.
                await first_chunk.wait()
                task.cancel()
                await proxy.aclose()
                out.ended_when_closed = len(out.ended)
            await task
    except asyncio.CancelledError:
        out.task_cancelled = True
    except ExceptionGroup:  # from the TaskGroup around the relay
        out.crashed = True
    finally:
        await proxy.aclose()
    return out


@dataclass(frozen=True)
class Case:
    id: str
    outcome: Outcome
    picked: bool  # a worker was chosen, so a slot was reserved and must be released once
    status: int  # status line the client got
    # "mock"; "down" (health says up, nothing listens); "unhealthy" (the only
    # worker is down, so the router has none); "full" (it is at its limit, with
    # one other request); "broken_picker" (policy raises);
    # or the HTTP status that the worker answers with
    upstream: str | int = "mock"
    cfg: dict[str, Any] = field(default_factory=dict)
    stream: bool = True
    max_tokens: int = 1000  # long enough that the stream is still running when the case acts
    mock_headers: dict[str, str] = field(default_factory=dict)
    no_body: bool = False
    disconnect_after: int | None = None
    block_send: bool = False
    block_end: bool = False
    break_send: bool = False
    cancel_after_first_chunk: bool = False


SLOW_PREFILL = {"X-Mock-TTFT-Ms": "3000"}

LIFECYCLE_CASES = [
    Case("completed", Outcome.OK, True, 200, max_tokens=3),
    Case("body_too_large", Outcome.BAD_REQUEST, False, 413, cfg={"max_body_bytes": 10}),
    Case("body_too_slow", Outcome.BAD_REQUEST, False, 408, cfg={"body_timeout": 0.2}, no_body=True),
    Case("no_worker", Outcome.NO_WORKER, False, 503, upstream="unhealthy"),
    Case("worker_full", Outcome.REJECTED, False, 429, upstream="full"),
    Case("picker_raises", Outcome.INTERNAL_ERROR, False, 503, upstream="broken_picker"),
    Case("upstream_down", Outcome.UPSTREAM_ERROR, True, 502, upstream="down"),
    Case("completed_without_a_body", Outcome.OK, True, 200, upstream=200),
    Case("upstream_rejects", Outcome.UPSTREAM_4XX, True, 400, upstream=400),
    Case("upstream_fails", Outcome.UPSTREAM_5XX, True, 500, upstream=500),
    Case(
        "timeout_before_headers",
        Outcome.REQUEST_TIMEOUT,
        True,
        504,
        cfg={"request_timeout": 0.2},
        stream=False,  # the mock sends no headers until the whole answer is ready
        mock_headers=SLOW_PREFILL,
    ),
    Case("idle_mid_stream", Outcome.UPSTREAM_IDLE, True, 200, cfg={"idle_timeout": 0.2}, mock_headers=SLOW_PREFILL),
    Case("disconnect_in_prefill", Outcome.CLIENT_CANCELLED, True, 200, mock_headers=SLOW_PREFILL, disconnect_after=0),
    Case("disconnect_in_decode", Outcome.CLIENT_CANCELLED, True, 200, disconnect_after=3),
    Case("client_write_timeout", Outcome.CLIENT_WRITE, True, 200, cfg={"write_timeout": 0.2}, block_send=True),
    Case(
        "client_write_timeout_at_the_end",
        Outcome.CLIENT_WRITE,
        True,
        200,
        cfg={"write_timeout": 0.2},
        max_tokens=3,
        block_end=True,
    ),
    Case("request_task_cancelled", Outcome.CANCELLED, True, 200, cancel_after_first_chunk=True),
    Case("bug", Outcome.INTERNAL_ERROR, True, 200, break_send=True),
]


def test_every_outcome_has_a_lifecycle_case() -> None:
    assert {c.outcome for c in LIFECYCLE_CASES} == set(Outcome)


@pytest.mark.parametrize("case", LIFECYCLE_CASES, ids=lambda c: c.id)
def test_request_lifecycle(serve, case: Case) -> None:
    """Every path a request can end on calls stream_end exactly once, with an
    outcome, after everything the request started upstream is closed, and
    releases the worker it reserved exactly once (none if it picked none).
    /metrics counts it once, whatever the outcome."""
    if case.upstream == "down":
        url = "http://127.0.0.1:1"  # nothing listens on port 1
    elif isinstance(case.upstream, int):
        url = serve(answers(case.upstream), lifespan="off")
    else:
        url = serve(MockServer(MockConfig(ttft=0.02, itl=0.02)), lifespan="off")
    registry = Registry([Worker("w0", httpx.URL(url))])
    registry.record_probe("w0", case.upstream != "unhealthy", "test")
    others = int(case.upstream == "full")  # requests in flight that are not this one
    router = Router(registry, "least-request", max_in_flight=others)
    registry.states[0].in_flight = others
    if case.upstream == "broken_picker":

        def broken(candidates, body):
            raise RuntimeError("bug in policy")

        router._policy = broken
    releases = 0
    router_release = router.release

    def counted_release(rs: RequestState) -> None:
        nonlocal releases
        releases += 1
        router_release(rs)

    router.release = counted_release  # type: ignore[method-assign]
    metrics = Metrics(router)
    # A prompt, so the router reserves real work (prefill and decode) to release.
    request = {"model": "mock", "prompt": "word " * 200, "stream": case.stream, "max_tokens": case.max_tokens}
    body = json.dumps(request).encode()
    headers = [(k.lower().encode(), v.encode()) for k, v in case.mock_headers.items()]

    got = asyncio.run(
        _run(
            Config(**case.cfg),
            router,
            metrics,
            body=None if case.no_body else body,
            headers=headers,
            disconnect_after=case.disconnect_after,
            block_send=case.block_send,
            block_end=case.block_end,
            break_send=case.break_send,
            cancel_after_first_chunk=case.cancel_after_first_chunk,
        )
    )

    assert len(got.ended) == 1, f"stream_end called {len(got.ended)} times"
    rs = got.ended[0]
    assert rs.outcome is case.outcome
    assert got.status == case.status
    assert got.picked == int(case.picked) and (rs.worker is not None) == case.picked
    assert got.pending_tasks == [], "stream_end ran before the request's tasks finished"
    assert got.open_upstream_responses == 0, "stream_end ran before the upstream response was closed"
    assert got.task_cancelled == case.cancel_after_first_chunk, "CancelledError must reach the caller, and only then"
    assert got.crashed == case.break_send, "an unexpected exception must reach the server, and only then"
    if case.cancel_after_first_chunk:
        assert got.ended_when_closed == 1, "aclose() returned before the cancelled request ended"
    # A client may send its next request as soon as it sees the end of this
    # one, so the slot must be free by then or the next pick counts it twice.
    assert got.in_flight_at_end in (None, others), "the client saw the end while its slot was still held"
    assert got.reserved_work_at_end in (None, 0), "the client saw the end while its work was still reserved"
    assert releases == int(case.picked), f"released {releases} times"
    w0 = registry.states[0]
    assert w0.in_flight == others, "reservation leaked"
    if case.picked:
        assert rs.selection is not None and rs.selection.work == Work(250, case.max_tokens), rs.selection
    assert (w0.reserved_prefill_tokens, w0.reserved_decode_tokens) == (0, 0), "reserved work leaked"
    assert w0.outcomes == ({str(case.outcome): 1} if case.picked else {}), w0.outcomes

    exported, outcome = scrape(metrics), str(case.outcome)
    ok, cut = case.outcome is Outcome.OK, case.status == 200 and case.outcome is not Outcome.OK
    assert exported.by("adaptiveserve_requests_total", "endpoint", "outcome") == {("completions", outcome): 1}
    assert exported.by("adaptiveserve_attempts_total", "worker", "outcome") == (
        {("w0", outcome): 1} if case.picked else {}
    )
    assert exported.by("adaptiveserve_streams_cut_total", "outcome") == ({(outcome,): 1} if cut else {})
    assert exported.total("adaptiveserve_ttfb_seconds_count") == int(ok)
    assert exported.total("adaptiveserve_worker_in_flight") == others
    assert not metrics._open, "a finished request is still in the open list, which would grow forever"


# --- Retries
#
# Two workers, a and b, under round robin, so a always gets the first attempt.


class Worker503:
    """Full, as vLLM says it with --max-num-queued-reqs. Answers after `delay` seconds."""

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        await read_all(receive)
        await asyncio.sleep(self.delay)
        await send({"type": "http.response.start", "status": 503, "headers": [(b"retry-after", b"7")]})
        await send({"type": "http.response.body", "body": b"queue full"})


async def dies_after_headers(scope, receive, send) -> None:
    """A stream that breaks before its first token: the client has the status line already."""
    if scope["type"] != "http":
        return
    await read_all(receive)
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await asyncio.sleep(0.05)


@contextmanager
def dies_before_headers() -> Iterator[str]:
    """A worker that accepts the connection and closes it without a word."""
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def run() -> None:
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return  # closed
                with conn:
                    conn.recv(65536)

        threading.Thread(target=run, daemon=True).start()
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        listener.shutdown(socket.SHUT_RDWR)


@dataclass(frozen=True)
class RetryCase:
    id: str
    a: Any  # the first worker: "refuses", "resets", an ASGI app, or an HTTP status
    b: Any  # the second one, or "down" (its health checks failed) or "full" (at its limit)
    outcome: Outcome
    status: int | None  # None: the client left before it got one
    on_a: str  # the outcome counted on each worker, "" for none
    on_b: str
    cfg: dict[str, Any] = field(default_factory=dict)
    stream: bool = True
    max_tokens: int = 3
    mock_headers: dict[str, str] = field(default_factory=dict)
    disconnect_after: int | None = None
    disconnect_in: float | None = None
    second_pick_raises: bool = False
    a_health: str = "up"  # afterwards


OK_MOCK = MockConfig(ttft=0.02, itl=0.01)

RETRY_CASES = [
    # Retried: the client had seen nothing.
    RetryCase("refused", "refuses", 200, Outcome.OK, 200, "upstream_error", "ok", a_health="down"),
    RetryCase("reset", "resets", 200, Outcome.OK, 200, "upstream_error", "ok"),
    RetryCase("worker_full", Worker503(), 200, Outcome.OK, 200, "upstream_5xx", "ok"),
    # Retried, and the second attempt has its own end.
    RetryCase(
        "both_refuse", "refuses", "refuses", Outcome.UPSTREAM_ERROR, 502, "upstream_error", "upstream_error",
        a_health="down",
    ),
    RetryCase("both_full", Worker503(), Worker503(), Outcome.UPSTREAM_5XX, 503, "upstream_5xx", "upstream_5xx"),
    RetryCase("second_rejects", "resets", 400, Outcome.UPSTREAM_4XX, 400, "upstream_error", "upstream_4xx"),
    RetryCase(
        "second_dies_mid_stream", "resets", OK_MOCK, Outcome.UPSTREAM_ERROR, 200, "upstream_error", "upstream_error",
        max_tokens=50, mock_headers={"X-Mock-Fail-After": "2"},
    ),
    RetryCase(
        "client_leaves_during_the_second", "resets", OK_MOCK, Outcome.CLIENT_CANCELLED, 200, "upstream_error",
        "client_cancelled", mock_headers=SLOW_PREFILL, disconnect_after=0,
    ),
    RetryCase(
        "client_leaves_before_the_second_answers", Worker503(), OK_MOCK, Outcome.CLIENT_CANCELLED, None,
        "upstream_5xx", "client_cancelled", stream=False, mock_headers=SLOW_PREFILL, disconnect_in=0.3,
    ),
    RetryCase(
        "one_cap_for_both", Worker503(delay=0.25), OK_MOCK, Outcome.REQUEST_TIMEOUT, 504, "upstream_5xx",
        "request_timeout", cfg={"request_timeout": 0.4}, stream=False, mock_headers=SLOW_PREFILL,
    ),
    RetryCase(
        "policy_breaks_on_the_second_pick", "resets", 200, Outcome.INTERNAL_ERROR, 503, "upstream_error", "",
        second_pick_raises=True,
    ),
    RetryCase(
        "policy_breaks_after_a_503", Worker503(), 200, Outcome.INTERNAL_ERROR, 503, "upstream_5xx", "",
        second_pick_raises=True,
    ),
    RetryCase("second_is_full", "resets", "full", Outcome.REJECTED, 429, "upstream_error", ""),
    # Not retried: there is nowhere to go, or it is turned off.
    RetryCase("refused_and_alone", "refuses", "down", Outcome.UPSTREAM_ERROR, 502, "upstream_error", "",
              a_health="down"),
    RetryCase("full_and_alone", Worker503(), "down", Outcome.UPSTREAM_5XX, 503, "upstream_5xx", ""),
    RetryCase("turned_off", "resets", 200, Outcome.UPSTREAM_ERROR, 502, "upstream_error", "", cfg={"retries": 0}),
    # Not retried: the worker answered, the client has waited, or it has the status line.
    RetryCase("worker_error", 500, 200, Outcome.UPSTREAM_5XX, 500, "upstream_5xx", ""),
    RetryCase("bad_request", 400, 200, Outcome.UPSTREAM_4XX, 400, "upstream_4xx", ""),
    RetryCase(
        "idle_before_headers", OK_MOCK, 200, Outcome.UPSTREAM_IDLE, 504, "upstream_idle_timeout", "",
        cfg={"idle_timeout": 0.2}, stream=False, mock_headers=SLOW_PREFILL,
    ),
    RetryCase("dies_after_the_status_line", dies_after_headers, 200, Outcome.UPSTREAM_ERROR, 200, "upstream_error",
              ""),
]  # fmt: skip


@pytest.mark.parametrize("case", RETRY_CASES, ids=lambda c: c.id)
def test_retry_lifecycle(serve, caplog, case: RetryCase) -> None:
    """A request that tries two workers holds one slot at a time, gives both
    back, and counts once on each worker and once as a request."""
    caplog.set_level(logging.INFO, logger="gateway.proxy")
    with ExitStack() as stack:

        def upstream(spec: Any) -> str:
            if spec == "resets":
                return stack.enter_context(dies_before_headers())
            if spec in ("refuses", "down", "full"):
                return f"http://127.0.0.{1 + next(unused)}:1"  # nothing listens on port 1
            if isinstance(spec, int):
                return serve(answers(spec), lifespan="off")
            return serve(MockServer(spec) if isinstance(spec, MockConfig) else spec, lifespan="off")

        unused = count()
        registry = Registry([Worker("a", httpx.URL(upstream(case.a))), Worker("b", httpx.URL(upstream(case.b)))])
        registry.record_probe("a", True, "test")
        registry.record_probe("b", case.b != "down", "test")
        others = int(case.b == "full")  # requests in flight on b that are not this one
        router = Router(registry, "round-robin", max_in_flight=others)
        registry.states[1].in_flight = others
        held: list[tuple[int, int]] = []  # slots on a and b right after each pick
        pick = router.pick

        def watched_pick(scope, body, exclude=frozenset()):
            if exclude and case.second_pick_raises:
                raise RuntimeError("bug in policy")
            return pick(scope, body, exclude)

        router.pick = watched_pick  # type: ignore[method-assign]
        release = router.release

        def watched_release(rs: RequestState) -> None:
            held.append(tuple(s.in_flight for s in registry.states))
            release(rs)

        router.release = watched_release  # type: ignore[method-assign]
        metrics = Metrics(router)
        request = {"prompt": "word " * 200, "stream": case.stream, "max_tokens": case.max_tokens}
        start = time.monotonic()
        got = asyncio.run(
            _run(
                Config(**case.cfg),
                router,
                metrics,
                body=json.dumps(request).encode(),
                headers=[(k.lower().encode(), v.encode()) for k, v in case.mock_headers.items()],
                disconnect_after=case.disconnect_after,
                block_send=False,
                block_end=False,
                break_send=False,
                cancel_after_first_chunk=False,
                disconnect_in=case.disconnect_in,
            )
        )
        took = time.monotonic() - start

    [rs] = got.ended
    assert (rs.outcome, got.status) == (case.outcome, case.status)
    a, b = registry.states
    assert (a.outcomes, b.outcomes) == ({case.on_a: 1}, {case.on_b: 1} if case.on_b else {})
    assert a.health == case.a_health, "only a refusal says that the worker is gone"
    b.in_flight -= others
    assert [(s.in_flight, s.reserved_prefill_tokens, s.reserved_decode_tokens) for s in (a, b)] == [(0, 0, 0)] * 2
    assert got.in_flight_at_end in (None, others) and got.reserved_work_at_end in (None, 0)
    assert got.pending_tasks == [] and got.open_upstream_responses == 0

    attempts = 2 if case.on_b else 1
    assert rs.attempts == got.picked == len(held) == attempts
    # The second slot is taken before the first is given back, never twice on one worker.
    assert held == ([(1, 1), (0, 1)] if attempts == 2 else [(1, others)])
    if "request_timeout" in case.cfg:
        assert took < 0.6, "the second attempt got a cap of its own"

    [log] = [r.fields for r in caplog.records if r.getMessage() == "request finished"]
    nowhere = case.second_pick_raises or case.b == "full"  # there is a second worker, but it did not get the request
    retried = attempts == 2 or nowhere
    assert log["attempts"] == attempts and log.get("first_worker") == ("a" if retried else None)
    assert log.get("worker") == (None if nowhere else "b" if attempts == 2 else "a")
    exported = scrape(metrics)
    assert exported.by("adaptiveserve_requests_total", "outcome") == {(str(case.outcome),): 1}
    assert exported.by("adaptiveserve_attempts_total", "worker", "outcome") == {
        key: 1 for key in (("a", case.on_a), ("b", case.on_b)) if key[1]
    }
    assert exported.total("adaptiveserve_ledger_corrections_total") == 0
    assert not metrics._open


def test_a_failure_without_an_alternative_is_relayed_unchanged(serve) -> None:
    """vLLM's own 503, with its body and headers, not one of the gateway's."""
    registry = Registry([Worker("a", httpx.URL(serve(Worker503(), lifespan="off")))])
    registry.record_probe("a", True, "test")
    gw = serve(build_app(Proxy(Config(), Router(registry, "least-request"))))
    r = httpx.post(gw + "/v1/completions", content=b"{}", trust_env=False)
    assert (r.status_code, r.content, r.headers["retry-after"]) == (503, b"queue full", "7")
    assert r.headers["x-worker-id"] == "a"


def test_the_second_worker_is_not_blamed_for_the_first_ones_refusal() -> None:
    """a refuses, and then the gateway has no file descriptor left for b. An
    error raised while another one is being handled carries that one as its
    context, all the way down, and would then look like a refusal by b."""
    registry = Registry([Worker("a", httpx.URL("http://a")), Worker("b", httpx.URL("http://b"))])
    for i in "ab":
        registry.record_probe(i, True, "test")
    errors = iter((REFUSED, NO_FILES))

    async def run() -> int | None:
        proxy = Proxy(Config(), Router(registry, "round-robin"))

        async def failing_send(request: httpx.Request, **kw: Any) -> httpx.Response:
            try:
                raise next(errors)  # here, as the operating system's errors are
            except OSError as e:
                raise httpx.ConnectError("All connection attempts failed") from e

        proxy.client.send = failing_send  # type: ignore[method-assign]
        status: int | None = None

        async def receive() -> dict[str, Any]:
            if status is None and not sent:
                sent.append(True)
                return {"type": "http.request", "body": b"{}", "more_body": False}
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def send(msg: dict[str, Any]) -> None:
            nonlocal status
            status = msg.get("status", status)

        sent: list[bool] = []
        scope = {"type": "http", "method": "POST", "path": "/v1/completions", "query_string": b"", "headers": []}
        await proxy(scope, receive, send)
        await proxy.aclose()
        return status

    assert asyncio.run(run()) == 502
    assert {s.worker.id: str(s.health) for s in registry.states} == {"a": "down", "b": "up"}


def test_relay_yields_while_catching_up(serve) -> None:
    """A client that stops reading lets the worker's output pile up in the
    gateway's upstream socket. Once it reads again, each read from the worker
    returns up to 64 KiB, ~400 small chunks that the relay could send without
    giving the loop back, stalling every other stream. It must yield every
    _YIELD_EVERY_CHUNKS chunks."""
    mock = MockServer(MockConfig(ttft=0, itl=0))
    url = serve(mock, lifespan="off")
    body = json.dumps({"model": "mock", "stream": True, "max_tokens": 600}).encode()
    steps = ChunksPerStep()
    received: list[bytes] = []

    async def run() -> None:
        proxy = Proxy(Config(), StaticPicker(Worker("w0", httpx.URL(url))))
        requested = False

        async def receive() -> dict[str, Any]:
            nonlocal requested
            if not requested:
                requested = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Event().wait()  # the client never hangs up
            raise AssertionError("unreachable")

        async def send(msg: dict[str, Any]) -> None:
            if not msg.get("body"):
                return
            if not received:
                # Stop reading until the worker has written all ~100 KiB,
                # which fits in the socket buffers on the way.
                deadline = time.monotonic() + 2
                while mock.stats().completed == 0 and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
            steps.chunk()
            received.append(msg["body"])

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/v1/completions",
            "raw_path": b"/v1/completions",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        }
        try:
            async with asyncio.timeout(5):
                await proxy(scope, receive, send)
        finally:
            await proxy.aclose()

    asyncio.run(run())
    events = [e for e in b"".join(received).split(b"\n\n") if e]
    assert len(events) == 601 and events[-1] == b"data: [DONE]", "the stream must arrive whole"
    assert steps.longest <= _YIELD_EVERY_CHUNKS, f"relayed {steps.longest} chunks without yielding"
    assert steps.longest == _YIELD_EVERY_CHUNKS, "no backlog formed, so the test proved nothing"
