"""The gateway's top-level ASGI app: /healthz, /v1/* to the proxy, and
lifespan handling so the upstream connection pool is closed on shutdown.

With a router (several --worker flags) it also serves /readyz and
/debug/workers, and runs the health monitor: the first probe round finishes
before the gateway takes traffic, and probing stops before the pool closes.
The same goes for the feed of cache events, if there is one. With metrics it
serves /metrics. None of these goes through the proxy, so none reserves a worker.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from gateway.health import HealthMonitor
from gateway.metrics import Metrics
from gateway.proxy import Proxy, Receive, Scope, Send
from gateway.registry import Health
from gateway.router import Router

if TYPE_CHECKING:  # it needs packages that a gateway without events does not have
    from gateway.kvevents import EventFeed


def build_app(
    proxy: Proxy,
    router: Router | None = None,
    monitor: HealthMonitor | None = None,
    metrics: Metrics | None = None,
    feed: EventFeed | None = None,
):
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await _lifespan(receive, send, proxy, monitor, feed)
        elif scope["type"] == "http":
            get = scope["method"] == "GET"
            path = scope["path"]
            if get and path == "/healthz":
                await _plain(send, 200, b"")
            elif get and path == "/readyz" and router is not None:
                if any(s.health is Health.UP for s in router.registry.states):
                    await _plain(send, 200, b"")
                else:
                    await _plain(send, 503, b"no healthy worker\n")
            elif get and path == "/debug/workers" and router is not None:
                body = json.dumps(router.snapshot()).encode()
                await _respond(send, 200, b"application/json", body)
            elif get and path == "/metrics" and metrics is not None:
                await _respond(send, 200, b"text/plain; version=0.0.4; charset=utf-8", metrics.render())
            elif path.startswith("/v1/"):
                await proxy(scope, receive, send)
            else:
                await _plain(send, 404, b"404 page not found\n")

    return app


async def _lifespan(
    receive: Receive, send: Send, proxy: Proxy, monitor: HealthMonitor | None, feed: EventFeed | None
) -> None:
    while True:
        msg = await receive()
        if msg["type"] == "lifespan.startup":
            if monitor is not None:
                await monitor.start()
            if feed is not None:
                await feed.start()
            await send({"type": "lifespan.startup.complete"})
        elif msg["type"] == "lifespan.shutdown":
            if feed is not None:
                await feed.aclose()
            if monitor is not None:
                await monitor.aclose()
            await proxy.aclose()
            await send({"type": "lifespan.shutdown.complete"})
            return


async def _plain(send: Send, status: int, body: bytes) -> None:
    await _respond(send, status, b"text/plain; charset=utf-8", body)


async def _respond(send: Send, status: int, content_type: bytes, body: bytes) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", content_type), (b"content-length", str(len(body)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})
