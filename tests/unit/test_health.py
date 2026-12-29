"""The health monitor against real upstream sockets. The monitor and the
registry run on this test's own event loop (asyncio.run), so the test reads
registry state on that loop; each upstream runs on its server thread."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

import httpx

from gateway.health import HealthMonitor
from gateway.proxy import Worker
from gateway.registry import Health, Registry

DEAD = "http://127.0.0.1:1"  # nothing listens on port 1


class Upstream:
    """Answers /health with `status` after `delay` seconds."""

    def __init__(self, status: int = 200, delay: float = 0.0) -> None:
        self.status = status
        self.delay = delay

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        if self.delay:
            await asyncio.sleep(self.delay)
        await send({"type": "http.response.start", "status": self.status, "headers": []})
        await send({"type": "http.response.body", "body": b""})


def registry(**urls: str) -> Registry:
    return Registry([Worker(i, httpx.URL(u)) for i, u in urls.items()], fail_threshold=2)


def health(reg: Registry) -> dict[str, Health]:
    return {s.worker.id: s.health for s in reg.states}


async def until(cond: Callable[[], bool], timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


def run(reg: Registry, body: Callable[[HealthMonitor], Awaitable[None]], **kw: float) -> None:
    async def main() -> None:
        mon = HealthMonitor(reg, **kw)
        try:
            await mon.start()
            await body(mon)
        finally:
            await mon.aclose()

    asyncio.run(main())


def test_first_probe_runs_at_startup_and_failures_are_isolated(serve) -> None:
    """With a 60 s interval, only the startup probe can have run: a healthy
    worker is up as soon as start() returns. A dead one and one that answers
    too late are down, and neither delayed the healthy one past the timeout."""
    ok = serve(Upstream(), lifespan="off")
    slow = serve(Upstream(delay=1.0), lifespan="off")
    reg = registry(ok=ok, dead=DEAD, slow=slow)

    async def body(mon: HealthMonitor) -> None:
        assert health(reg) == {"ok": Health.UP, "dead": Health.DOWN, "slow": Health.DOWN}

    start = time.monotonic()
    run(reg, body, interval=60, timeout=0.2)
    assert time.monotonic() - start < 1.0, "start() or aclose() waited past the probe timeout"


def test_threshold_then_recovery(serve, caplog) -> None:
    up = Upstream()
    reg = registry(a=serve(up, lifespan="off"))

    async def body(mon: HealthMonitor) -> None:
        a = reg.states[0]
        assert a.health is Health.UP
        up.status = 503
        await until(lambda: a.health is Health.DOWN)
        assert a.consecutive_failures == 2, "went down before the threshold"
        up.status = 200
        await until(lambda: a.health is Health.UP)

    with caplog.at_level(logging.INFO, logger="gateway.registry"):
        run(reg, body, interval=0.05, timeout=0.5)

    # Only the registry's: on a busy machine asyncio's debug mode also logs that a test server started slowly.
    records = [r for r in caplog.records if r.name == "gateway.registry"]
    seen = [(r.getMessage(), r.fields.get("from"), r.fields.get("to")) for r in records]
    assert seen == [
        ("worker health changed", "unknown", "up"),
        ("worker probe failed", None, None),  # one failure: still up
        ("worker health changed", "up", "down"),
        ("worker health changed", "down", "up"),
    ]
    assert records[2].fields["reason"] == "status 503"
    assert reg.states[0].transitions == 3


def test_aclose_stops_probing(serve) -> None:
    reg = registry(a=serve(Upstream(), lifespan="off"))
    leftover: list[str] = []

    async def main() -> None:
        mon = HealthMonitor(reg, interval=0.05, timeout=0.5)
        await mon.start()
        await asyncio.sleep(0.15)
        await mon.aclose()
        this = asyncio.current_task()
        leftover.extend(t.get_name() for t in asyncio.all_tasks() if t is not this)

    asyncio.run(main())
    assert leftover == []
