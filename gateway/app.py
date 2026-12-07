"""The gateway's top-level ASGI app: /healthz, /v1/* to the proxy, and
lifespan handling so the upstream connection pool is closed on shutdown."""

from __future__ import annotations

from gateway.proxy import Proxy, Receive, Scope, Send


def build_app(proxy: Proxy):
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await _lifespan(receive, send, proxy)
        elif scope["type"] == "http":
            if scope["path"] == "/healthz" and scope["method"] == "GET":
                await _plain(send, 200, b"")
            elif scope["path"].startswith("/v1/"):
                await proxy(scope, receive, send)
            else:
                await _plain(send, 404, b"404 page not found\n")

    return app


async def _lifespan(receive: Receive, send: Send, proxy: Proxy) -> None:
    while True:
        msg = await receive()
        if msg["type"] == "lifespan.startup":
            await send({"type": "lifespan.startup.complete"})
        elif msg["type"] == "lifespan.shutdown":
            await proxy.aclose()
            await send({"type": "lifespan.shutdown.complete"})
            return


async def _plain(send: Send, status: int, body: bytes) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"text/plain; charset=utf-8"), (b"content-length", str(len(body)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})
