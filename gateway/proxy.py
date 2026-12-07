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

Everything runs on one event loop. A hook or helper that blocks stalls every
stream at once, so hooks must be fast and must never do I/O.
"""

from __future__ import annotations

import asyncio
import http
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

import httpx

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]


@dataclass(frozen=True)
class Worker:
    """One upstream inference server."""

    id: str
    url: httpx.URL


class Picker(Protocol):
    """Chooses a worker for a request. Week 1 uses StaticPicker; Week 2 adds
    round-robin and least-request; Week 3 adds prefix-aware routing, which is
    why the already-read body is passed in. Return None if no worker is
    available. Must not block (it runs on the event loop)."""

    def pick(self, scope: Scope, body: bytes) -> Worker | None: ...


@dataclass(frozen=True)
class StaticPicker:
    """Always returns the same worker."""

    worker: Worker

    def pick(self, scope: Scope, body: bytes) -> Worker | None:
        return self.worker


class Outcome(StrEnum):
    """How a proxied request ended. Logged on every request; later the metrics label."""

    OK = "ok"
    BAD_REQUEST = "bad_request"
    NO_WORKER = "no_worker"
    CLIENT_CANCELLED = "client_cancelled"
    UPSTREAM_ERROR = "upstream_error"
    UPSTREAM_IDLE = "upstream_idle_timeout"
    REQUEST_TIMEOUT = "request_timeout"
    CLIENT_WRITE = "client_write_error"


@dataclass
class RequestState:
    """Passed to hooks and logged when the request finishes. Times are
    time.monotonic() seconds."""

    id: str
    method: str
    path: str
    start: float
    worker: Worker | None = None
    first_byte_at: float | None = None  # None if no body byte was ever relayed
    bytes: int = 0
    status: int = 0  # status sent to the client (0 if none was sent)
    outcome: Outcome | None = None
    # True when a failure happened after the status line was sent: the client
    # sees a stream cut off mid-body, without its final `data: [DONE]`.
    truncated: bool = False
    err: BaseException | None = None


Hook = Callable[[RequestState], None]


@dataclass
class Hooks:
    """Optional callbacks. They run on the event loop, so they must be fast and
    must not block or await anything."""

    worker_picked: Hook | None = None
    first_byte: Hook | None = None
    stream_end: Hook | None = None  # always called exactly once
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


class _BodyTooLarge(Exception):
    pass


class _ClientGone(Exception):
    pass


class _ClientWriteError(Exception):
    """Writing to the client failed or missed its per-write deadline."""


class Proxy:
    """ASGI app that forwards each request to a picked worker and relays the
    response chunk by chunk. Call aclose() on shutdown."""

    def __init__(
        self,
        cfg: Config,
        picker: Picker,
        hooks: Hooks | None = None,
        log: logging.Logger | None = None,
    ) -> None:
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
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=256, keepalive_expiry=90),
            # Workers are local: ignore HTTP(S)_PROXY and .netrc, which
            # clusters often set.
            trust_env=False,
            follow_redirects=False,
        )
        # Drop httpx's default headers (Accept-Encoding: gzip, User-Agent, ...)
        # so the upstream sees exactly the client's headers and never
        # compresses a response we did not ask to compress.
        for name in list(self.client.headers.keys()):
            del self.client.headers[name]

    async def aclose(self) -> None:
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
        try:
            await self._serve(scope, receive, send, rs)
        finally:
            self._finish(rs)

    async def _serve(self, scope: Scope, receive: Receive, send: Send, rs: RequestState) -> None:
        # The body is read into memory on purpose: Week 3 hashes the prompt
        # prefix and Week 5 retries on another worker before the first byte.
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
            worker = self.picker.pick(scope, body)
        except Exception as e:  # a broken picker means no worker, not a crash
            await self._fail(send, rs, 503, Outcome.NO_WORKER, e)
            return
        if worker is None:
            await self._fail(send, rs, 503, Outcome.NO_WORKER, None)
            return
        rs.worker = worker
        if self.hooks.worker_picked:
            self.hooks.worker_picked(rs)

        # Race the relay against the client going away. uvicorn's send() is a
        # silent no-op after a disconnect, so a watcher is the only reliable
        # signal. Cancelling the relay exits `client.stream(...)`, which closes
        # the upstream connection, which makes the worker stop generating.
        relay = asyncio.create_task(self._relay(scope, send, body, worker, rs))
        watcher = asyncio.create_task(_wait_disconnect(receive))
        try:
            await asyncio.wait({relay, watcher}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            watcher.cancel()
            if not relay.done():
                relay.cancel()
        try:
            await relay
        except asyncio.CancelledError:
            if _being_cancelled():
                raise  # the server is shutting down: let it propagate
            self._mark(rs, Outcome.CLIENT_CANCELLED, _ClientGone("client disconnected"))

    async def _relay(self, scope: Scope, send: Send, body: bytes, worker: Worker, rs: RequestState) -> None:
        cap = asyncio.timeout(self.cfg.request_timeout)
        try:
            async with cap:
                req = self.client.build_request(
                    scope["method"],
                    _target_url(worker.url, scope),
                    headers=_upstream_headers(scope, rs.id),
                    content=body,
                )
                resp = await self.client.send(req, stream=True)
                try:
                    rs.status = resp.status_code
                    await self._send(
                        send,
                        {
                            "type": "http.response.start",
                            "status": resp.status_code,
                            "headers": _response_headers(resp.headers.raw, rs.id, worker.id),
                        },
                    )
                    # aiter_raw: bytes exactly as the worker sent them, never
                    # decompressed or re-chunked.
                    async for chunk in resp.aiter_raw():
                        if not chunk:
                            continue
                        if rs.first_byte_at is None:
                            rs.first_byte_at = time.monotonic()
                            if self.hooks.first_byte:
                                self.hooks.first_byte(rs)
                        await self._send(send, {"type": "http.response.body", "body": chunk, "more_body": True})
                        rs.bytes += len(chunk)
                    await self._send(send, {"type": "http.response.body", "body": b"", "more_body": False})
                    rs.outcome = Outcome.OK
                finally:
                    await resp.aclose()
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
        """Handles errors before any status line was sent to the client."""
        rs.outcome, rs.err, rs.status = outcome, err, status
        text = f"{http.HTTPStatus(status).phrase}\n".encode()
        headers = [
            (b"content-type", b"text/plain; charset=utf-8"),
            (b"x-content-type-options", b"nosniff"),
            (b"content-length", str(len(text)).encode()),
            (b"x-request-id", rs.id.encode()),
        ]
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

    def _finish(self, rs: RequestState) -> None:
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
        if rs.worker is not None:
            fields["worker"] = rs.worker.id
        if rs.first_byte_at is not None:
            fields["ttfb_ms"] = _ms(rs.start, rs.first_byte_at)
        # Never log request or response bodies: prompts may be private.
        if rs.err is not None:
            fields["error"] = str(rs.err) or type(rs.err).__name__
            self.log.warning("request finished", extra={"fields": fields})
        else:
            self.log.info("request finished", extra={"fields": fields})


# --- helpers


def _being_cancelled() -> bool:
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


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
    "RequestState",
    "StaticPicker",
    "Worker",
]
