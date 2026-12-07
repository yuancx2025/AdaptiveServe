from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from gateway.app import build_app
from gateway.proxy import Config, Hooks, Outcome, Proxy, RequestState, StaticPicker, Worker, _target_url
from mockworker import Config as MockConfig
from mockworker import Server as MockServer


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


def test_upstream_down_is_502(serve) -> None:
    gw, ended = gateway(serve, "http://127.0.0.1:1")  # nothing listens on port 1
    r = httpx.post(gw + "/v1/completions", content=b"{}", trust_env=False)
    assert r.status_code == 502
    assert ended.wait_first().outcome is Outcome.UPSTREAM_ERROR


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
