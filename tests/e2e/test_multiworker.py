"""The gateway in front of two mock workers over real sockets, with the
registry, a routing policy and the health monitor wired as in production.

Registry state lives on the gateway's server thread, so tests read it only
through GET /debug/workers. Every test ends with drained(): each worker's
in-flight count and reserved work are back to 0, so no path leaks a
reservation or its work.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack

import httpx
import pytest

from gateway.app import build_app
from gateway.cacheview import CacheView
from gateway.cost import CostModel
from gateway.health import HealthMonitor
from gateway.kvindex import BLOCK_BYTES
from gateway.proxy import Config, Proxy, StaticPicker, Worker
from gateway.registry import Registry
from gateway.router import POLICIES, Affinity, Router
from mockworker import Config as MockConfig
from mockworker import Server as MockServer
from tests.conftest import running, wait_for
from tests.e2e.test_e2e import stream


class Switchable:
    """A mock worker whose /health can be made to fail (503) while it keeps
    serving: a worker that is alive but failing its checks."""

    def __init__(self, mock: MockServer) -> None:
        self.mock = mock
        self.healthy = True  # set from the test thread; read on the server thread

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["path"] == "/health" and not self.healthy:
            await send({"type": "http.response.start", "status": 503, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        await self.mock(scope, receive, send)


def mock(ttft: float = 0.01, itl: float = 0.005) -> MockServer:
    return MockServer(MockConfig(ttft=ttft, itl=itl))


def gateway(
    serve,
    policy: str,
    upstreams: dict[str, str],
    interval: float = 0.05,
    index_blocks: int = 0,
    load_gap: int = 8,
    cost: CostModel | None = None,
    cfg: Config | None = None,
    speculation: str = "lru",
    limit: int = 0,
) -> str:
    registry = Registry([Worker(i, httpx.URL(u)) for i, u in upstreams.items()], fail_threshold=2)
    index = CacheView(upstreams, speculation, index_blocks * BLOCK_BYTES) if index_blocks else None
    router = Router(registry, policy, index, Affinity(load_gap=load_gap), cost, max_in_flight=limit)
    monitor = HealthMonitor(registry, interval=interval, timeout=0.5)
    return serve(build_app(Proxy(cfg or Config(), router), router, monitor))


def workers(gw: str) -> dict[str, dict]:
    r = httpx.get(gw + "/debug/workers", trust_env=False)
    assert r.status_code == 200
    return {w["id"]: w for w in r.json()["workers"]}


def drained(gw: str) -> dict[str, dict]:
    """Waits until no worker has a request in flight; returns the snapshot.
    A slot and its work are released together, so the work is 0 by then."""
    wait_for(lambda: all(w["in_flight"] == 0 for w in workers(gw).values()))
    after = workers(gw)
    ledger = {i: (w["reserved_prefill_tokens"], w["reserved_decode_tokens"]) for i, w in after.items()}
    assert ledger == {i: (0, 0) for i in after}, f"reserved work leaked: {ledger}"
    return after


def complete(gw: str, max_tokens: int = 2, headers: dict[str, str] | None = None) -> tuple[int, str | None]:
    """A non-streaming completion. Returns the status and X-Worker-ID."""
    body = {"model": "mock", "max_tokens": max_tokens}
    r = httpx.post(gw + "/v1/completions", json=body, headers=headers or {}, trust_env=False, timeout=10)
    return r.status_code, r.headers.get("x-worker-id")


def test_ready_after_the_startup_probe(serve) -> None:
    """With a 60 s interval, only the startup probe can have marked the workers up."""
    gw = gateway(serve, "least-request", {"a": serve(mock(), lifespan="off"), "b": serve(mock(), lifespan="off")}, 60)
    assert httpx.get(gw + "/readyz", trust_env=False).status_code == 200
    assert {i: w["health"] for i, w in workers(gw).items()} == {"a": "up", "b": "up"}
    assert httpx.get(gw + "/healthz", trust_env=False).status_code == 200


def test_round_robin_alternates(serve) -> None:
    gw = gateway(serve, "round-robin", {"a": serve(mock(), lifespan="off"), "b": serve(mock(), lifespan="off")})
    assert [complete(gw) for _ in range(4)] == [(200, "a"), (200, "b"), (200, "a"), (200, "b")]
    assert {i: w["outcomes"] for i, w in drained(gw).items()} == {"a": {"ok": 2}, "b": {"ok": 2}}


def test_least_request_burst_splits_evenly(serve, caplog) -> None:
    """Ten streams held open in prefill: each pick saw the reservations of
    the picks before it, so the two workers carry five each."""
    gw = gateway(serve, "least-request", {"a": serve(mock(), lifespan="off"), "b": serve(mock(), lifespan="off")})
    caplog.set_level(logging.INFO, logger="gateway.proxy")
    with ThreadPoolExecutor(10) as pool:
        runs = [pool.submit(stream, gw, 2, {"X-Mock-TTFT-Ms": "1000"}) for _ in range(10)]
        wait_for(lambda: sum(w["in_flight"] for w in workers(gw).values()) == 10)
        assert {i: w["in_flight"] for i, w in workers(gw).items()} == {"a": 5, "b": 5}
        for r in runs:
            events, status, err = r.result()
            assert err is None and status == 200 and events[-1].data == "[DONE]"
    assert {i: w["outcomes"] for i, w in drained(gw).items()} == {"a": {"ok": 5}, "b": {"ok": 5}}
    wait_for(lambda: sum(record.getMessage() == "request finished" for record in caplog.records) == 10)
    logs = [record.fields for record in caplog.records if record.getMessage() == "request finished"]
    for worker_id in ("a", "b"):
        assert sorted(row["in_flight_at_selection"] for row in logs if row["worker"] == worker_id) == list(range(5))
    assert all(0 <= row["routing_duration_ms"] < row["duration_ms"] for row in logs)


def test_least_request_favors_the_faster_worker(serve) -> None:
    """A worker that finishes requests sooner has fewer in flight, so it gets
    more of them. (Round robin would split them evenly.)"""
    fast, slow = serve(mock(itl=0.005), lifespan="off"), serve(mock(itl=0.05), lifespan="off")
    gw = gateway(serve, "least-request", {"fast": fast, "slow": slow})

    def client(_: int) -> list[str | None]:
        return [complete(gw, max_tokens=10)[1] for _ in range(5)]

    with ThreadPoolExecutor(8) as pool:
        served = Counter(w for ids in pool.map(client, range(8)) for w in ids)
    assert served["fast"] + served["slow"] == 40
    assert served["fast"] >= 2 * served["slow"], served
    drained(gw)


def test_unhealthy_worker_gets_no_traffic_then_recovers(serve) -> None:
    b = Switchable(mock())
    gw = gateway(serve, "round-robin", {"a": serve(mock(), lifespan="off"), "b": serve(b, lifespan="off")})
    b.healthy = False
    wait_for(lambda: workers(gw)["b"]["health"] == "down")
    assert {complete(gw)[1] for _ in range(6)} == {"a"}
    b.healthy = True
    wait_for(lambda: workers(gw)["b"]["health"] == "up")
    assert {complete(gw)[1] for _ in range(4)} == {"a", "b"}
    after = drained(gw)
    assert after["b"]["transitions"] == 3, "unknown->up, up->down, down->up"
    assert after["a"]["transitions"] == 1


def test_all_workers_down_is_503(serve, caplog) -> None:
    a, b = Switchable(mock()), Switchable(mock())
    gw = gateway(serve, "least-request", {"a": serve(a, lifespan="off"), "b": serve(b, lifespan="off")})
    a.healthy = b.healthy = False
    wait_for(lambda: all(w["health"] == "down" for w in workers(gw).values()))
    caplog.set_level(logging.INFO, logger="gateway.proxy")
    assert complete(gw) == (503, None)
    wait_for(lambda: any(record.getMessage() == "request finished" for record in caplog.records))
    log = next(record.fields for record in caplog.records if record.getMessage() == "request finished")
    assert log["outcome"] == "no_worker"
    assert log["routing_duration_ms"] >= 0
    assert "in_flight_at_selection" not in log
    assert httpx.get(gw + "/readyz", trust_env=False).status_code == 503
    assert all(w["outcomes"] == {} for w in drained(gw).values()), "a 503 must not reserve a worker"


def test_the_log_times_the_attempt_that_was_answered(serve, caplog) -> None:
    """The first worker takes 0.3 s to say that its queue is full. Benchmarks
    line routed_at up with what the worker in the same log line did."""

    async def full(scope, receive, send) -> None:
        healthy = scope["path"] == "/health"
        await asyncio.sleep(0 if healthy else 0.3)
        await send({"type": "http.response.start", "status": 200 if healthy else 503, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    caplog.set_level(logging.INFO, logger="gateway.proxy")
    gw = gateway(serve, "round-robin", {"a": serve(full, lifespan="off"), "b": serve(mock(), lifespan="off")})
    sent = time.time()
    assert complete(gw) == (200, "b")
    wait_for(lambda: any(r.getMessage() == "request finished" for r in caplog.records))
    [log] = [r.fields for r in caplog.records if r.getMessage() == "request finished"]
    assert (log["first_worker"], log["worker"]) == ("a", "b")
    assert sent + 0.3 <= log["routed_at"] < log["released_at"] <= time.time()


def test_client_disconnect_cancels_and_releases_while_another_stream_completes(serve) -> None:
    a, b = mock(itl=0.03), mock(itl=0.08)
    gw = gateway(serve, "least-request", {"a": serve(a, lifespan="off"), "b": serve(b, lifespan="off")})
    with httpx.Client(trust_env=False, timeout=10) as client:
        with client.stream("POST", gw + "/v1/completions", json={"max_tokens": 1000, "stream": True}) as dropped:
            assert dropped.headers["x-worker-id"] == "a"
            dropped_lines = dropped.iter_lines()
            assert next(dropped_lines).startswith("data: {")
            assert complete(gw) == (200, "b")  # advances the tie-break back to a
            wait_for(lambda: workers(gw)["b"]["in_flight"] == 0)
            # Worker a remains busy when the next stream starts.
            with httpx.Client(trust_env=False, timeout=10) as other:
                with other.stream("POST", gw + "/v1/completions", json={"max_tokens": 15, "stream": True}) as kept:
                    assert kept.headers["x-worker-id"] == "b"
                    assert {wid: w["in_flight"] for wid, w in workers(gw).items()} == {"a": 1, "b": 1}
                    dropped.close()
                    wait_for(lambda: a.stats().cancelled == 1 and workers(gw)["a"]["in_flight"] == 0)
                    assert [line for line in kept.iter_lines() if line.startswith("data: ")][-1] == "data: [DONE]"
    after = drained(gw)
    assert after["a"]["outcomes"] == {"client_cancelled": 1}
    assert after["b"]["outcomes"] == {"ok": 2}
    assert b.stats().cancelled == 0


def test_crash_mid_stream_truncates_and_releases(serve) -> None:
    gw = gateway(serve, "least-request", {"a": serve(mock(), lifespan="off")})
    events, status, err = stream(gw, 10, {"X-Mock-Fail-After": "3"})
    assert status == 200 and len(events) == 3 and err is not None
    assert all(e.data != "[DONE]" for e in events)
    assert drained(gw)["a"]["outcomes"] == {"upstream_error": 1}


def test_idle_timeout_mid_stream_truncates_and_releases(serve) -> None:
    gw = gateway(serve, "least-request", {"a": serve(mock(), lifespan="off")}, cfg=Config(idle_timeout=0.2))
    events, status, err = stream(gw, 10, {"X-Mock-ITL-Ms": "2000"})
    assert status == 200 and len(events) == 1 and err is not None
    assert drained(gw)["a"]["outcomes"] == {"upstream_idle_timeout": 1}


def test_worker_gone_between_probes_is_502_and_releases(serve) -> None:
    """The worker passed its startup probe, then died before the next one
    (60 s away): the request fails before any byte was sent, with 502."""
    with running(mock(), lifespan="off") as url:
        gw = gateway(serve, "least-request", {"a": url}, interval=60)
        assert workers(gw)["a"]["health"] == "up"
    assert complete(gw)[0] == 502
    assert drained(gw)["a"]["outcomes"] == {"upstream_error": 1}


@pytest.mark.parametrize("policy", POLICIES)
def test_no_request_fails_because_a_worker_died_between_probes(serve, policy: str) -> None:
    """b dies right after a good probe, and the next one is 60 s away. It has
    nothing in flight, so least-request would choose it again and again. The
    first request that does moves to a and takes b out, so no other one does."""
    with ExitStack() as stack:
        b = stack.enter_context(running(mock(), lifespan="off"))
        gw = gateway(serve, policy, {"b": b, "a": serve(mock(), lifespan="off")}, interval=60, index_blocks=100)
        assert complete(gw) == (200, "b")
    assert Counter(complete(gw) for _ in range(10)) == {(200, "a"): 10}
    after = drained(gw)
    assert (after["b"]["health"], after["b"]["transitions"]) == ("down", 2)
    assert after["b"]["outcomes"] == {"ok": 1, "upstream_error": 1}
    assert after["a"]["outcomes"] == {"ok": 10}


def test_a_worker_that_dies_under_load_costs_only_the_streams_it_had_started(serve, caplog) -> None:
    """Forty requests arrive, eight at a time, as b dies. The two streams it
    had started are cut, and never sent again. Every other request is
    answered, whichever worker it met."""
    caplog.set_level(logging.INFO, logger="gateway.proxy")
    with ThreadPoolExecutor(4) as streams, ThreadPoolExecutor(8) as pool, ExitStack() as stack:
        b = stack.enter_context(running(mock(itl=0.2), lifespan="off"))
        gw = gateway(serve, "least-request", {"b": b, "a": serve(mock(), lifespan="off")}, interval=60)
        started = [streams.submit(stream, gw, 100) for _ in range(4)]
        wait_for(lambda: workers(gw)["b"]["in_flight"] == 2 and workers(gw)["a"]["outcomes"].get("ok") == 2)
        time.sleep(0.1)  # both have their first token
        stack.pop_all().close()  # b is gone
        after = [pool.submit(complete, gw) for _ in range(40)]
        assert Counter(r.result() for r in after) == {(200, "a"): 40}
        cut = [r.result() for r in started if r.result()[2] is not None]
    assert [status for _, status, _ in cut] == [200, 200]
    drained(gw)
    wait_for(lambda: sum(r.getMessage() == "request finished" for r in caplog.records) == 44)
    logs = [r.fields for r in caplog.records if r.getMessage() == "request finished"]
    assert [r["attempts"] for r in logs if r["truncated"]] == [1, 1], "a started stream must not be sent again"
    retried = [r for r in logs if r["attempts"] == 2]
    assert retried and all((r["first_worker"], r["worker"], r["route_reason"]) == ("b", "a", "retry") for r in retried)


@pytest.mark.parametrize("path", ["/readyz", "/debug/workers"])
def test_static_gateway_has_no_worker_endpoints(serve, path: str) -> None:
    proxy = Proxy(Config(), StaticPicker(Worker("w0", httpx.URL(serve(mock(), lifespan="off")))))
    gw = serve(build_app(proxy))
    assert httpx.get(gw + path, trust_env=False).status_code == 404


# --- A limit on the requests in flight


class Counted:
    """A mock worker that remembers the most completions it ever had at once."""

    def __init__(self, mock: MockServer) -> None:
        self.mock, self.now, self.most = mock, 0, 0

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/v1/"):
            return await self.mock(scope, receive, send)
        self.now += 1
        self.most = max(self.most, self.now)
        try:
            await self.mock(scope, receive, send)
        finally:
            self.now -= 1


@pytest.mark.parametrize("policy", ["least-request", "cost-aware"])
def test_no_worker_holds_more_than_the_limit(serve, caplog, policy: str) -> None:
    """100 requests, 24 at a time, for two workers that may hold 4 each."""
    caplog.set_level(logging.INFO, logger="gateway.proxy")
    a, b = Counted(mock(ttft=0.05)), Counted(mock(ttft=0.05))
    upstreams = {"a": serve(a, lifespan="off"), "b": serve(b, lifespan="off")}
    gw = gateway(serve, policy, upstreams, interval=60, index_blocks=100, limit=4)

    async def send_all() -> list[httpx.Response]:
        slots = asyncio.Semaphore(24)

        async def send(client: httpx.AsyncClient, n: int) -> httpx.Response:
            async with slots:
                body = {"prompt": f"{n}" * 300, "max_tokens": 2}
                return await client.post(gw + "/v1/completions", json=body, headers={"X-Request-ID": f"r{n}"})

        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
            return await asyncio.gather(*(send(client, n) for n in range(100)))

    # One client: making one per request would starve the servers' threads.
    got = asyncio.run(send_all(), debug=False)
    statuses = Counter(r.status_code for r in got)
    assert statuses.keys() == {200, 429} and statuses.total() == 100, statuses
    assert (a.most, b.most) == (4, 4), "the limit was passed, or never reached"
    for n, r in enumerate(got):
        if r.status_code == 429:
            assert (r.headers["retry-after"], r.headers["x-request-id"]) == ("1", f"r{n}")
            assert "x-worker-id" not in r.headers and r.text == "Too Many Requests\n"
    after = drained(gw)
    assert sum(w["outcomes"].get("ok", 0) for w in after.values()) == statuses[200]
    debug = httpx.get(gw + "/debug/workers", trust_env=False).json()
    assert debug["admission"] == {"max_in_flight": 4, "rejected": statuses[429]}
    wait_for(lambda: sum(r.getMessage() == "request finished" for r in caplog.records) == 100)
    rejected = [r for r in caplog.records if getattr(r, "fields", {}).get("outcome") == "rejected"]
    assert len(rejected) == statuses[429]
    # Expected under load, so not a warning.
    assert all(r.levelno == logging.INFO and "worker" not in r.fields for r in rejected)
    assert httpx.get(gw + "/readyz", trust_env=False).status_code == 200


def test_ready_and_healthy_while_every_worker_is_full(serve) -> None:
    """A health check must not take the gateway away because it is busy."""
    gw = gateway(serve, "least-request", caching_mocks(serve), limit=1)
    with httpx.Client(trust_env=False, timeout=10) as client, ExitStack() as stack:
        assert {hold(stack, client, gw, "x", 10) for _ in range(2)} == {"a", "b"}
        assert complete(gw) == (429, None)
        assert httpx.get(gw + "/readyz", trust_env=False).status_code == 200
    drained(gw)
    assert complete(gw)[0] == 200


def test_one_prefix_shared_by_all_traffic_uses_both_workers(serve) -> None:
    """The policy ignores load here (queue weight 0), so only the limit can
    move a request away from the worker that has the prefix."""
    gw = gateway(serve, "cost-aware", caching_mocks(serve), index_blocks=200, cost=CostModel(queue_weight=0), limit=2)
    assert post(gw, SHARED, 1) == "a"
    with httpx.Client(trust_env=False, timeout=10) as client, ExitStack() as stack:
        assert [hold(stack, client, gw, SHARED, 10) for _ in range(3)] == ["a", "a", "b"]
    assert drained(gw)["b"]["prefix"]["reasons"] == {"spill": 1}


# --- Prefix-aware routing, in front of mocks with a prefix cache


@pytest.mark.parametrize("policy", ["least-request", "prefix-aware"])
def test_predicted_hits_match_the_workers_caches(serve, policy: str) -> None:
    """Ten prefixes of 8 blocks do not fit one worker's 48-block cache, but do
    fit both. One request at a time, the index must agree exactly with what
    the workers count, whether or not the policy uses it."""
    mocks = {i: MockServer(MockConfig(ttft=0, itl=0, cache_blocks=48)) for i in "ab"}
    gw = gateway(serve, policy, {i: serve(m, lifespan="off") for i, m in mocks.items()}, index_blocks=48)
    rng = random.Random(1)
    with httpx.Client(trust_env=False) as client:
        for n in range(100):
            prompt = f"{rng.randrange(10)}" * 8 * BLOCK_BYTES + f"question {n}"
            assert client.post(gw + "/v1/completions", json={"prompt": prompt, "max_tokens": 1}).status_code == 200
    after = drained(gw)
    predicted = {i: w["prefix"]["matched_bytes"] for i, w in after.items()}
    assert predicted == {i: m.cache.hit_tokens * 4 for i, m in mocks.items()}
    share = sum(predicted.values()) / sum(w["prefix"]["prompt_bytes"] for w in after.values())
    if policy == "prefix-aware":
        assert share > 0.85, share  # 90 of 100 requests can hit
    else:
        assert share < 0.7, share


def test_hot_prefix_spills_over_at_the_load_gap(serve) -> None:
    mocks = {i: serve(MockServer(MockConfig(ttft=0.01, itl=0.005, cache_blocks=100)), lifespan="off") for i in "ab"}
    gw = gateway(serve, "prefix-aware", mocks, index_blocks=100, load_gap=2)
    body = {"prompt": "p" * 8 * BLOCK_BYTES, "max_tokens": 2, "stream": True}

    def held() -> int:
        r = httpx.post(gw + "/v1/completions", json=body, headers={"X-Mock-TTFT-Ms": "1000"}, trust_env=False)
        return r.status_code

    with ThreadPoolExecutor(6) as pool:
        runs = [pool.submit(held) for _ in range(6)]
        wait_for(lambda: sum(w["in_flight"] for w in workers(gw).values()) == 6)
        assert {i: w["in_flight"] for i, w in workers(gw).items()} == {"a": 3, "b": 3}
        assert [r.result() for r in runs] == [200] * 6
    reasons = {i: w["prefix"]["reasons"] for i, w in drained(gw).items()}
    assert reasons["a"]["no_match"] == 1 and reasons["b"]["load"] == 1, reasons


@pytest.mark.parametrize(
    ("outcome", "headers"),
    [
        ("ok", {"X-Mock-TTFT-Ms": "500"}),
        ("upstream_error", {"X-Mock-TTFT-Ms": "500", "X-Mock-Fail-After": "1"}),
        ("upstream_idle_timeout", {"X-Mock-TTFT-Ms": "30000"}),
        ("request_timeout", {"X-Mock-TTFT-Ms": "30000"}),
        ("client_cancelled", {"X-Mock-TTFT-Ms": "30000"}),
    ],
)
def test_an_in_flight_prompt_is_forgotten_however_its_request_ends(serve, outcome: str, headers: dict) -> None:
    limits = {"upstream_idle_timeout": Config(idle_timeout=0.8), "request_timeout": Config(request_timeout=0.8)}
    up = {"a": serve(mock(), lifespan="off")}
    gw = gateway(serve, "cost-aware", up, index_blocks=1, cfg=limits.get(outcome), speculation="in-flight")
    body = {"prompt": SHARED, "max_tokens": 3, "stream": True}
    with httpx.Client(trust_env=False, timeout=10) as client:
        with client.stream("POST", gw + "/v1/completions", json=body, headers=headers) as r:
            assert r.status_code == 200
            assert workers(gw)["a"]["prefix"]["indexed_blocks"] == 48
            if outcome == "ok":
                r.read()
            elif outcome != "client_cancelled":
                with pytest.raises(httpx.RemoteProtocolError):
                    r.read()
    wait_for(lambda: workers(gw)["a"]["outcomes"] == {outcome: 1})
    assert drained(gw)["a"]["prefix"]["indexed_blocks"] == 0


def test_a_prompt_that_never_reached_its_worker_is_forgotten(serve) -> None:
    with running(mock(), lifespan="off") as url:
        gw = gateway(serve, "cost-aware", {"a": url}, interval=60, index_blocks=1, speculation="in-flight")
    r = httpx.post(gw + "/v1/completions", json={"prompt": SHARED, "max_tokens": 1}, trust_env=False)
    assert r.status_code == 502
    assert drained(gw)["a"]["prefix"] | {"reasons": {}} == {
        "prompt_bytes": len(SHARED),
        "matched_bytes": 0,
        "indexed_blocks": 0,
        "reasons": {},
    }


def test_a_retried_prompt_moves_to_the_worker_that_answers(serve) -> None:
    """b dies right after a good probe. While a runs the request, only a is assumed to have its prompt."""
    with running(mock(), lifespan="off") as b:
        up = {"b": b, "a": serve(mock(), lifespan="off")}
        gw = gateway(serve, "cost-aware", up, interval=60, index_blocks=1, speculation="in-flight")

    def blocks() -> dict[str, int]:
        return {i: w["prefix"]["indexed_blocks"] for i, w in workers(gw).items()}

    with httpx.Client(trust_env=False, timeout=10) as client, ExitStack() as stack:
        assert hold(stack, client, gw, SHARED, 1) == "a"
        assert blocks() == {"b": 0, "a": 48}
    assert drained(gw)["b"]["outcomes"] == {"upstream_error": 1}
    assert blocks() == {"b": 0, "a": 0}


# --- Cost-aware routing, in front of mocks with a prefix cache


def caching_mocks(serve) -> dict[str, str]:
    return {i: serve(MockServer(MockConfig(ttft=0.01, itl=0.005, cache_blocks=200)), lifespan="off") for i in "ab"}


def post(gw: str, prompt: str, max_tokens: int) -> str | None:
    """A streamed completion read to the end. Returns X-Worker-ID."""
    body = {"model": "mock", "prompt": prompt, "max_tokens": max_tokens, "stream": True}
    r = httpx.post(gw + "/v1/completions", json=body, trust_env=False, timeout=10)
    assert r.status_code == 200
    return r.headers.get("x-worker-id")


def hold(stack: ExitStack, client: httpx.Client, gw: str, prompt: str, max_tokens: int) -> str | None:
    """Opens a stream that stays in prefill (the status line comes first) and
    returns its X-Worker-ID. Leaving the stack closes it: a client cancel."""
    body = {"model": "mock", "prompt": prompt, "max_tokens": max_tokens, "stream": True}
    headers = {"X-Mock-TTFT-Ms": "30000"}
    r = stack.enter_context(client.stream("POST", gw + "/v1/completions", json=body, headers=headers))
    assert r.status_code == 200
    return r.headers.get("x-worker-id")


SHARED = "p" * 48 * BLOCK_BYTES  # 3,072 tokens at 4 bytes each, as in Week 3's P2


def test_cost_aware_keeps_a_repeated_prefix_on_one_worker(serve) -> None:
    gw = gateway(serve, "cost-aware", caching_mocks(serve), index_blocks=200)
    assert {post(gw, SHARED + f" question {n}", 4) for n in range(6)} == {"a"}
    after = drained(gw)
    assert after["a"]["prefix"]["reasons"] == {"no_match": 1, "affinity": 5}
    assert after["b"]["outcomes"] == {}


def test_cost_aware_diverts_from_a_busy_cache(serve) -> None:
    """A long stream on the worker with the cache outweighs what the cache
    saves (0.3 × 1.27 ms × 1,000 tokens ≈ 381 > 223), so the next request
    with that prefix goes to the idle worker and pays for its prefill."""
    gw = gateway(serve, "cost-aware", caching_mocks(serve), index_blocks=200)
    with httpx.Client(trust_env=False, timeout=10) as client, ExitStack() as stack:
        assert hold(stack, client, gw, SHARED + " long", 1000) == "a"
        assert post(gw, SHARED + " short", 4) == "b"
    after = drained(gw)
    assert {i: w["prefix"]["reasons"] for i, w in after.items()} == {"a": {"no_match": 1}, "b": {"load": 1}}
    assert {i: w["outcomes"] for i, w in after.items()} == {"a": {"client_cancelled": 1}, "b": {"ok": 1}}


def test_cost_aware_prefers_more_short_streams_to_one_long_one(serve) -> None:
    """Least-request would send the next request to a (1 in flight, b has 3).
    Cost-aware compares work: a's one stream may run 2,000 tokens, b's three
    at most 10 each."""
    gw = gateway(serve, "cost-aware", caching_mocks(serve), index_blocks=200)
    with httpx.Client(trust_env=False, timeout=10) as client, ExitStack() as stack:
        assert [hold(stack, client, gw, "x", n) for n in (2000, 10, 10, 10)] == ["a", "b", "b", "b"]
        assert {i: w["in_flight"] for i, w in workers(gw).items()} == {"a": 1, "b": 3}
        assert post(gw, "x", 10) == "b"
    after = drained(gw)
    assert {i: w["outcomes"] for i, w in after.items()} == {
        "a": {"client_cancelled": 1},
        "b": {"client_cancelled": 3, "ok": 1},
    }
