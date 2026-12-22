"""Shared test fixtures.

`serve(app)` runs an ASGI app under a real uvicorn server on a free loopback
port, in a background thread with its own event loop. This is the stand-in
for Go's httptest.NewServer: streaming, flushing and disconnects only behave
realistically over real sockets (httpx's ASGITransport cannot model them).

Servers use the stdlib asyncio loop (not uvloop) so PYTHONASYNCIODEBUG=1
works: `make test` sets it, and the `no_blocked_loop` fixture fails any test
in which a callback held the event loop for more than 100 ms. That is the
Python counterpart of Go's -race check: on one event loop, blocking is the
bug that hurts every stream at once.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from typing import Any

import pytest
import uvicorn


@contextmanager
def running(app: Any, *, lifespan: str = "on") -> Iterator[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(
        app,
        loop="asyncio",
        lifespan=lifespan,
        log_config=None,
        access_log=False,
        timeout_graceful_shutdown=1,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("test server did not start")
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()


@pytest.fixture
def serve() -> Iterator[Callable[..., str]]:
    """serve(app, lifespan="on"|"off") -> base URL. Servers stop in reverse
    order at the end of the test (the gateway before its upstream)."""
    with ExitStack() as stack:
        yield lambda app, **kw: stack.enter_context(running(app, **kw))


class _SlowCallbacks(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.hits: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        # asyncio debug mode: "Executing <Handle ...> took 0.123 seconds".
        # Server start-up and shutdown are not request handling: skip them.
        if msg.startswith("Executing") and " took " in msg and "Server.serve" not in msg:
            self.hits.append(msg)


@pytest.fixture(autouse=True)
def no_blocked_loop() -> Iterator[None]:
    handler = _SlowCallbacks()
    logger = logging.getLogger("asyncio")
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)
    assert not handler.hits, "event loop was blocked:\n" + "\n".join(handler.hits)


class ChunksPerStep:
    """Counts the body chunks a task sends without giving the event loop back.

    Call chunk() at every body chunk, from the task that sends it. The first
    chunk of a run schedules a marker callback, which the loop runs only once
    that task yields; a chunk that finds the marker has run starts a new run.
    `longest` is the most chunks sent in one task step. Unlike debug mode's
    callback timings, it does not depend on how fast the machine is."""

    def __init__(self) -> None:
        self.longest = 0
        self._run = 0
        self._yielded = True

    def chunk(self) -> None:
        if self._yielded:
            self._run, self._yielded = 0, False
            asyncio.get_running_loop().call_soon(self._mark)
        self._run += 1
        self.longest = max(self.longest, self._run)

    def _mark(self) -> None:
        self._yielded = True


def wait_for(cond: Callable[[], bool], timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")
