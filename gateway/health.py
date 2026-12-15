"""Active health checks. Probes every worker's /health on an interval and
hands each result to the registry, which decides when a worker goes up or
down (docs/decisions/0005-routing-state.md).

The monitor has its own HTTP client, so probe deadlines stay separate from
the proxy's streaming timeouts.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

from gateway.proxy import Worker
from gateway.registry import Registry


class HealthMonitor:
    """Call start() before serving traffic and aclose() at shutdown."""

    def __init__(
        self, registry: Registry, interval: float = 2.0, timeout: float = 1.0, log: logging.Logger | None = None
    ) -> None:
        self.registry = registry
        self.interval = interval
        self.timeout = timeout
        self.log = log or logging.getLogger("gateway.health")
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),  # never httpx's 5 s default
            trust_env=False,  # workers are local: ignore HTTP(S)_PROXY, which clusters often set
            follow_redirects=False,
        )
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Probes every worker once, then keeps probing in the background.

        The interval is a pause after each round. A slow round adds its own
        runtime before the next interval begins.
        Returns within about one probe timeout, whether or not any worker
        answered, so no request meets a registry where every worker is still
        unknown only because the first interval has not passed."""
        await self._probe_all()
        self._task = asyncio.create_task(self._loop(), name="health-monitor")

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            # asyncio.wait, not await: waits for the loop to stop without
            # raising its CancelledError here, so a cancellation of the
            # caller itself is still the only one that propagates.
            await asyncio.wait([self._task])
        await self.client.aclose()

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            await self._probe_all()

    async def _probe_all(self) -> None:
        workers = [s.worker for s in self.registry.states]
        results = await asyncio.gather(*(self._probe(w) for w in workers), return_exceptions=True)
        for w, r in zip(workers, results, strict=True):
            if isinstance(r, Exception):  # a bug: keep probing the others and the next round
                self.log.error("health probe crashed", extra={"fields": {"worker": w.id}}, exc_info=r)

    async def _probe(self, worker: Worker) -> None:
        try:
            async with asyncio.timeout(self.timeout):
                resp = await self.client.get(str(worker.url).rstrip("/") + "/health")
            ok, reason = resp.status_code == 200, f"status {resp.status_code}"
        except TimeoutError:
            ok, reason = False, f"no answer within {self.timeout}s"
        except (httpx.HTTPError, OSError) as e:
            ok, reason = False, f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        self.registry.record_probe(worker.id, ok, reason)
