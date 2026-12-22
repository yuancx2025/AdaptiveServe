"""The gateway in front of the mock worker over real TCP sockets, checking the
Week 1 streaming contract:

  1. chunks reach the client as they are produced (no buffering);
  2. a client disconnect cancels the worker's generation;
  3. a worker crash mid-stream truncates the stream (no [DONE]);
  4. a silent worker is cut off by the idle timer;
  5. long streams survive the body-read timeout (there is no whole-response
     timeout anywhere);
  6. concurrent streams progress together on the gateway's one event loop;
  7. a worker that streams faster than the relay does not make it hold the
     event loop while it catches up.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx

from gateway.app import build_app
from gateway.proxy import _YIELD_EVERY_CHUNKS, Config, Proxy, StaticPicker, Worker
from mockworker import Config as MockConfig
from mockworker import Server as MockServer
from tests.conftest import ChunksPerStep, wait_for


@dataclass
class Stack:
    gateway: str
    mock: MockServer


def new_stack(serve, mutate: Callable[[Config], None] | None = None) -> Stack:
    mock = MockServer(MockConfig(ttft=0.020, itl=0.010))
    upstream = serve(mock, lifespan="off")
    # Production limits, except a short body-read timeout to prove it does
    # not cut off streams that outlive it.
    cfg = Config(body_timeout=0.3)
    if mutate:
        mutate(cfg)
    proxy = Proxy(cfg, StaticPicker(Worker("mock-0", httpx.URL(upstream))))
    return Stack(serve(build_app(proxy)), mock)


@dataclass
class Event:
    data: str
    at: float


def stream(
    gw: str, max_tokens: int, headers: dict[str, str] | None = None, stop_after: int = 0
) -> tuple[list[Event], int, Exception | None]:
    """Posts a streaming completion. Returns the SSE data events, the status,
    and the error that ended the stream (None on a clean end). Leaving early
    (stop_after) closes the connection, which is how a client cancels."""
    body = {"model": "mock", "stream": True, "max_tokens": max_tokens}
    events: list[Event] = []
    status = 0
    with httpx.Client(trust_env=False, timeout=10) as c:
        try:
            with c.stream("POST", gw + "/v1/completions", json=body, headers=headers or {}) as r:
                status = r.status_code
                for line in r.iter_lines():
                    if line.startswith("data: "):
                        events.append(Event(line.removeprefix("data: "), time.monotonic()))
                        if stop_after and len(events) == stop_after:
                            return events, status, None
        except httpx.HTTPError as e:  # e.g. incomplete chunked read after a truncation
            return events, status, e
    return events, status, None


def test_streams_incrementally(serve) -> None:
    s = new_stack(serve)
    events, status, err = stream(s.gateway, 5, {"X-Mock-ITL-Ms": "60"})
    assert err is None and status == 200
    assert len(events) == 6 and events[-1].data == "[DONE]", "want 5 tokens + [DONE]"
    # 5 tokens 60 ms apart: if the proxy buffered, they would arrive together.
    spread = events[4].at - events[0].at
    assert spread >= 0.18, f"tokens arrived within {spread:.3f}s; the proxy is buffering"


def test_client_cancel_stops_worker(serve) -> None:
    s = new_stack(serve)
    events, _, _ = stream(s.gateway, 1000, stop_after=3)
    assert len(events) == 3
    wait_for(lambda: s.mock.stats().cancelled == 1)
    assert s.mock.stats().completed == 0, f"worker finished a cancelled request: {s.mock.stats()}"


def test_worker_crash_truncates_stream(serve) -> None:
    s = new_stack(serve)
    events, status, err = stream(s.gateway, 10, {"X-Mock-Fail-After": "3"})
    assert status == 200, "headers were already sent"
    assert len(events) == 3
    assert all(e.data != "[DONE]" for e in events), "truncated stream must not end with [DONE]"
    assert err is not None, "the client should see the body cut off, not a clean end"


def test_idle_timeout_cancels_silent_worker(serve) -> None:
    s = new_stack(serve, lambda c: setattr(c, "idle_timeout", 0.2))
    start = time.monotonic()
    events, status, err = stream(s.gateway, 4, {"X-Mock-TTFT-Ms": "3000"})
    elapsed = time.monotonic() - start
    assert elapsed < 2, f"idle timer did not fire: request took {elapsed:.2f}s"
    assert status == 200 and events == [] and err is not None, "want 200 and an empty, truncated stream"
    wait_for(lambda: s.mock.stats().cancelled == 1)


def test_long_stream_outlives_body_timeout(serve) -> None:
    s = new_stack(serve)  # body_timeout is 0.3 s in new_stack
    events, status, err = stream(s.gateway, 8, {"X-Mock-ITL-Ms": "100"})
    assert err is None and status == 200, err
    assert len(events) == 9 and events[8].data == "[DONE]", "a ~800 ms stream must complete"


def test_concurrent_streams_progress_independently(serve) -> None:
    s = new_stack(serve)
    with ThreadPoolExecutor(2) as pool:
        runs = [pool.submit(stream, s.gateway, 8, {"X-Mock-ITL-Ms": "50"}) for _ in range(2)]
        results = [r.result() for r in runs]
    for events, status, err in results:
        assert err is None and status == 200, err
        assert len(events) == 9 and events[-1].data == "[DONE]"
    (a, _, _), (b, _, _) = results
    # Each stream takes ~400 ms. If the gateway served them one after the
    # other, one would start only after the other ended.
    assert max(a[0].at, b[0].at) < min(a[-1].at, b[-1].at), "the streams did not overlap"


def test_unpaced_stream_does_not_hold_the_loop(serve) -> None:
    """With no delay between tokens the worker outruns the relay, and a
    backlog builds in the gateway's upstream socket. Relaying it in one go
    held the loop for ~170 ms under `make test`, which the no_blocked_loop
    fixture reports; counting chunks per task step catches it at any speed."""
    mock = MockServer(MockConfig())
    proxy = Proxy(Config(), StaticPicker(Worker("mock-0", httpx.URL(serve(mock, lifespan="off")))))
    inner = build_app(proxy)
    steps = ChunksPerStep()

    async def counting(scope, receive, send) -> None:
        async def counted(msg) -> None:
            if msg.get("body"):
                steps.chunk()
            await send(msg)

        await inner(scope, receive, counted)

    events, status, err = stream(serve(counting), 4000, {"X-Mock-ITL-Ms": "0"})
    assert err is None and status == 200, err
    assert len(events) == 4001 and events[-1].data == "[DONE]"
    assert steps.longest <= _YIELD_EVERY_CHUNKS, f"relayed {steps.longest} chunks without yielding"
