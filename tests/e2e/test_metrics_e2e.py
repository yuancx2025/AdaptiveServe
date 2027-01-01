"""GET /metrics of a gateway wired as in production, in front of workers over
real sockets. What Prometheus is told must be what the clients, the request
log and /debug/workers say."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from gateway.app import build_app
from gateway.cacheview import CacheView
from gateway.health import HealthMonitor
from gateway.kvindex import BLOCK_BYTES
from gateway.metrics import TTFB_SLO, Metrics
from gateway.proxy import Config, Proxy, StaticPicker, Worker
from gateway.registry import Registry
from gateway.router import Router
from mockworker import Config as MockConfig
from mockworker import Server as MockServer
from tests.conftest import running, wait_for
from tests.e2e.test_e2e import stream
from tests.e2e.test_multiworker import complete, drained, mock, workers
from tests.unit.test_metrics import Scrape


def gateway(serve, policy: str, upstreams: dict[str, str], cfg: Config | None = None) -> str:
    registry = Registry([Worker(i, httpx.URL(u)) for i, u in upstreams.items()])
    router = Router(registry, policy, CacheView(upstreams, "lru", 200 * BLOCK_BYTES))
    metrics = Metrics(router)
    # Only the probe at startup, so that a busy test machine cannot take a worker out.
    monitor = HealthMonitor(registry, interval=60, timeout=2)
    return serve(build_app(Proxy(cfg or Config(), router, metrics.hooks()), router, monitor, metrics))


def scrape(gw: str) -> Scrape:
    r = httpx.get(gw + "/metrics", trust_env=False)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain; version=0.0.4")
    return Scrape(r.content)


async def silent(scope, receive, send) -> None:
    """A worker that passes its health checks, accepts requests and never answers one."""
    if scope["type"] == "http" and scope["path"] == "/health":
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})
    elif scope["type"] == "http":
        while (await receive())["type"] != "http.disconnect":
            pass


def test_a_silent_worker_is_overdue_long_before_its_request_ends(serve) -> None:
    """Every other metric waits for the request to end, here at the idle timeout."""
    idle_timeout = 3 * TTFB_SLO
    upstreams = {"silent": serve(silent, lifespan="off"), "ok": serve(mock(itl=0.05), lifespan="off")}
    gw = gateway(serve, "round-robin", upstreams, Config(idle_timeout=idle_timeout))

    def overdue() -> dict[tuple[str, ...], float]:
        return scrape(gw).by("adaptiveserve_worker_overdue_requests", "worker")

    with ThreadPoolExecutor(2) as pool:
        sent = time.monotonic()
        stuck = pool.submit(complete, gw)
        wait_for(lambda: workers(gw)["silent"]["in_flight"] == 1)
        streaming = pool.submit(stream, gw, 45)  # over 2 s, but it has its first token
        assert overdue() == {}
        wait_for(lambda: overdue() == {("silent",): 1}, timeout=2 * TTFB_SLO)
        assert time.monotonic() - sent > TTFB_SLO
        assert not stuck.done() and not streaming.done()
        assert scrape(gw).total("adaptiveserve_requests_total") == 0, "no request has ended yet"

        assert stuck.result()[0] == 504
        assert time.monotonic() - sent > idle_timeout
        assert streaming.result()[2] is None
    drained(gw)
    got = scrape(gw)
    assert got.by("adaptiveserve_worker_overdue_requests", "worker") == {}
    assert got.by("adaptiveserve_attempts_total", "worker", "outcome") == {
        ("silent", "upstream_idle_timeout"): 1,
        ("ok", "ok"): 1,
    }


def test_metrics_request_log_and_debug_workers_agree(serve, caplog) -> None:
    """200 requests, 10 at a time, of every kind that a client or a worker can cause."""
    caplog.set_level(logging.INFO, logger="gateway.proxy")
    upstreams = {
        i: serve(MockServer(MockConfig(ttft=0.05, itl=0.02, cache_blocks=200)), lifespan="off") for i in ("a", "b")
    }
    gw = gateway(serve, "cost-aware", upstreams)

    async def send(client: httpx.AsyncClient, kind: str, n: int) -> None:
        path, headers, stop_after = "/v1/completions", {}, None
        body = {"prompt": f"{n % 5}" * 8 * BLOCK_BYTES + f"question {n}", "max_tokens": 5, "stream": True}
        if kind == "whole":
            body["stream"] = False
        elif kind == "chat":
            path, body = "/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 3}
        elif kind == "cancelled":
            body["max_tokens"], stop_after = 1000, 2
        elif kind == "crashed":
            headers["X-Mock-Fail-After"] = "2"
        elif kind == "rejected":
            body = "not an object"  # the worker answers 400
        try:
            async with client.stream("POST", gw + path, json=body, headers=headers) as r:
                lines = 0
                async for line in r.aiter_lines():
                    lines += bool(line)
                    if lines == stop_after:
                        return  # closes the connection
            assert r.status_code == (400 if kind == "rejected" else 200) and kind != "crashed"
        except httpx.RemoteProtocolError:
            assert kind == "crashed"

    sent = {"streamed": 70, "whole": 30, "chat": 30, "cancelled": 30, "crashed": 20, "rejected": 20}

    async def send_all() -> None:
        kinds = [kind for kind, count in sent.items() for _ in range(count)]
        random.Random(1).shuffle(kinds)
        slots = asyncio.Semaphore(10)

        async def one(client: httpx.AsyncClient, kind: str, n: int) -> None:
            async with slots:
                await send(client, kind, n)

        async with httpx.AsyncClient(trust_env=False, timeout=20) as client:
            await asyncio.gather(*(one(client, kind, n) for n, kind in enumerate(kinds)))

    # The no_blocked_loop guard is for the servers. Debug mode here would only
    # slow them down, because the clients share their interpreter lock.
    asyncio.run(send_all(), debug=False)

    def log() -> list[dict]:
        return [r.fields for r in caplog.records if r.getMessage() == "request finished"]

    wait_for(lambda: len(log()) == 200)
    debug, got, rows = drained(gw), scrape(gw), log()

    def logged(*fields: str, where=lambda row: True) -> dict[tuple[str, ...], float]:
        return dict(Counter(tuple(row[f] for f in fields) for row in rows if where(row)))

    def shown(value) -> dict[tuple[str, ...], float]:
        """A dict per worker in /debug/workers, keyed like the metric."""
        return {(i, k): n for i, w in debug.items() for k, n in value(w).items()}

    # What the clients did.
    assert got.by("adaptiveserve_requests_total", "endpoint", "outcome") == {
        ("completions", "ok"): sent["streamed"] + sent["whole"],
        ("chat", "ok"): sent["chat"],
        ("completions", "client_cancelled"): sent["cancelled"],
        ("completions", "upstream_error"): sent["crashed"],
        ("completions", "upstream_4xx"): sent["rejected"],
    }
    assert got.total("adaptiveserve_unreadable_prompts_total") == sent["chat"] + sent["rejected"]
    # The request log.
    assert got.by("adaptiveserve_requests_total", "outcome") == logged("outcome")
    assert got.by("adaptiveserve_streams_cut_total", "outcome") == logged("outcome", where=lambda r: r["truncated"])
    answered = [r for r in rows if r["outcome"] == "ok"]
    assert got.by("adaptiveserve_ttfb_seconds_count", "worker", "reason") == logged(
        "worker", "route_reason", where=lambda r: r in answered
    )
    assert got.total("adaptiveserve_ttfb_seconds_sum") == pytest.approx(sum(r["ttfb_ms"] for r in answered) / 1000)
    assert got.total("adaptiveserve_ttfb_seconds_bucket", le="1.0") == sum(r["ttfb_ms"] <= 1000 for r in answered)
    # The request log and /debug/workers.
    attempts = got.by("adaptiveserve_attempts_total", "worker", "outcome")
    assert attempts == logged("worker", "outcome") == shown(lambda w: w["outcomes"])
    reasons = got.by("adaptiveserve_route_reasons_total", "worker", "reason")
    assert reasons == logged("worker", "route_reason") == shown(lambda w: w["prefix"]["reasons"])
    assert {reason for _, reason in reasons} >= {"affinity", "no_match"}, "the mix must exercise the cache"
    for metric, field, key in (
        ("adaptiveserve_prompt_bytes_total", "prompt_bytes", "prompt_bytes"),
        ("adaptiveserve_matched_bytes_total", "prefix_matched_bytes", "matched_bytes"),
    ):
        for i, w in debug.items():
            in_log = sum(r[field] for r in rows if r["worker"] == i)
            assert got.total(metric, worker=i) == in_log == w["prefix"][key]
    # Nothing is left open, and nothing had to be repaired.
    for gauge in ("in_flight", "reserved_tokens", "overdue_requests"):
        assert got.by(f"adaptiveserve_worker_{gauge}", "worker") == {}
    assert got.total("adaptiveserve_ledger_corrections_total") == 0


def test_a_retried_request_is_one_request_and_two_attempts(serve) -> None:
    """The client saw one good answer. Counting only attempts would show an error that nobody got."""
    with running(mock(), lifespan="off") as dying:
        gw = gateway(serve, "cost-aware", {"dying": dying, "other": serve(mock(), lifespan="off")})
        assert [complete(gw) for _ in range(2)] == [(200, "dying"), (200, "other")]
    assert complete(gw) == (200, "other")  # it was dying's turn
    drained(gw)
    got = scrape(gw)
    assert got.by("adaptiveserve_requests_total", "endpoint", "outcome") == {("completions", "ok"): 3}
    assert got.by("adaptiveserve_attempts_total", "worker", "outcome") == {
        ("dying", "ok"): 1,
        ("dying", "upstream_error"): 1,
        ("other", "ok"): 2,
    }
    assert got.by("adaptiveserve_retries_total", "first_worker") == {("dying",): 1}
    reasons = got.by("adaptiveserve_route_reasons_total", "worker", "reason")
    assert reasons == {("dying", "no_match"): 2, ("other", "no_match"): 1, ("other", "retry"): 1}
    first_bytes = got.by("adaptiveserve_ttfb_seconds_count", "worker", "reason")
    assert first_bytes == {("dying", "no_match"): 1, ("other", "no_match"): 1, ("other", "retry"): 1}
    # The index could not read any of the three prompts, one of which it saw twice.
    assert got.total("adaptiveserve_unreadable_prompts_total") == 3
    assert got.by("adaptiveserve_worker_up", "worker") == {("other",): 1}


def test_static_gateway_has_metrics_too(serve) -> None:
    picker = StaticPicker(Worker("w0", httpx.URL(serve(mock(), lifespan="off"))))
    metrics = Metrics(picker)
    gw = serve(build_app(Proxy(Config(), picker, metrics.hooks()), metrics=metrics))
    assert complete(gw) == (200, "w0")
    wait_for(lambda: scrape(gw).total("adaptiveserve_requests_total") == 1)
    got = scrape(gw)
    assert got.by("adaptiveserve_requests_total", "endpoint", "outcome") == {("completions", "ok"): 1}
    assert got.by("adaptiveserve_ttfb_seconds_count", "worker", "reason") == {("w0", "none"): 1}
