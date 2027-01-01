"""CPU-only checks of the follow-up workload, analysis and decision evidence."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict

import httpx
import pytest

from benchmarks.cache_sim import shared_prefix_prompts, simulate
from benchmarks.week4_posthoc import cohort, detailed, percentile, queue_window
from benchmarks.week4_replay import joined, replay
from benchmarks.week4_screen import COST, Probe, decide, episodes, trace
from gateway.cacheview import CacheView
from gateway.proxy import RequestState, Worker
from gateway.registry import Registry
from gateway.router import Router


@pytest.mark.parametrize("candidate,nblocks", [("C1", 4), ("C2", 6)])
def test_rotation_schedule(candidate, nblocks):
    jobs, acts, ranks = trace(candidate, 6, 4101)
    assert (jobs, acts, ranks) == trace(candidate, 6, 4101)
    assert sum(j.measured for j in jobs) == 1600
    assert len({p for rr in ranks.values() for p, _ in rr}) == nblocks * 40
    for epoch, active in ranks.items():
        assert len(active) == len({x[0] for x in active}) == 80
        if epoch:
            old = ranks[epoch - 1]
            assert active[1::2] == old[::2]  # old newcomer order becomes retained even ranks
            assert not set(p for p, _ in active[::2]) & set(p for p, _ in old)
    assert all(j.epoch == int(j.at_ms // 30_000) and ranks[j.epoch][j.rank - 1] == (j.prefix, j.episode) for j in jobs)
    assert {j.output for j in jobs} == {64, 384}


def test_fixed_control_and_policy_independent_probe():
    jobs, acts, ranks = trace("C0", 6, 4101, 20)
    assert len(acts) == 80 and all(r == ranks[0] for r in ranks.values())
    items = jobs[:40]
    kwargs = dict(rate=6, cost=COST, arrival_offsets_ms=[j.at_ms for j in items])
    prompts = shared_prefix_prompts([j.prefix for j in items], 3072, 192)
    outputs = [j.output for j in items]
    normal = simulate("cost-aware", prompts, outputs, 0, **kwargs)
    probe = Probe()
    observed = simulate("cost-aware", prompts, outputs, 0, dispatch_probe=probe, **kwargs)
    assert normal == observed
    records = episodes(items, acts, {0: ranks[0]}, probe.rows)
    assert sum(r["requests"] for r in records) == len(items) and any(r["requests"] == 0 for r in records)


def test_gate_requires_two_seeds():
    assert decide([{"rate": 6, "coverage_pass": True}, {"rate": 6, "coverage_pass": False}]) == []
    assert decide([{"rate": 6, "coverage_pass": True}] * 2) == [6]


def test_explicit_offsets_reject_corrupt_trace():
    for times in ([1, 0], [0, float("nan")], [0], [-1, 1]):
        with pytest.raises(ValueError):
            simulate("least-request", [b"a", b"b"], 2, 0, rate=6, arrival_offsets_ms=times)


def fixture():
    return {
        "completed": 2,
        "failed": 0,
        "duration": 5,
        "ttfts": [0.1, 0.3],
        "latencies": [0.1, 0.4],
        "output_lens": [1, 4],
        "input_lens": [32, 32],
        "start_times": [10, 11],
    }


def test_posthoc_math_and_empty_cohort():
    d = detailed(fixture(), 2)
    assert percentile([0, 100], 0.95) == 95
    assert d[0]["tpot"] == 0
    assert cohort(d, 1, 5)["cohort"] == 1
    assert cohort(d, 1.01, 5)["p95_ttft_ms"] is None
    assert cohort(d, 0, 5)["goodput_per_original_duration"] == 0.4


@pytest.mark.parametrize(
    "update",
    [
        {"failed": 1},
        {"ttfts": [0.2]},
        {"start_times": [2, 1]},
        {"duration": 0},
        {"latencies": [0.01, 0.4]},
        {"output_lens": [0, 5]},
    ],
)
def test_reject_invalid_results(update):
    with pytest.raises(ValueError):
        detailed({**fixture(), **update}, 2)


def test_queue_requires_paired_samples():
    with pytest.raises(ValueError):
        queue_window([], 1, 2)


@pytest.mark.parametrize("policy", ["least-request", "prefix-aware", "cost-aware"])
def test_diagnostic_has_no_effect_on_route_and_ledger(policy):
    routers = []
    for diagnostic in (False, True):
        ids = ["replica-a", "replica-b"]
        reg = Registry([Worker(i, httpx.URL(f"http://{i}")) for i in ids])
        for i in ids:
            reg.record_probe(i, True, "test")
        routers.append(Router(reg, policy, CacheView(ids, "lru", 768000), cost=COST, benchmark_diagnostics=diagnostic))
    holds = [[], []]
    for n in range(15):
        body = json.dumps({"prompt": "x" * 12288 + str(n), "max_tokens": 64 if n % 2 else 384}).encode()
        choices = [r.pick({"path": "/v1/completions"}, body) for r in routers]
        a, b = choices
        assert a.worker == b.worker and a.work == b.work and a.prefix_matched_bytes == b.prefix_matched_bytes
        assert a.route_evidence is None and b.route_evidence is not None
        assert len(b.route_evidence.candidates) == 2
        assert {x.worker for x in b.route_evidence.candidates} == {"replica-a", "replica-b"}
        if n == 0:
            assert all(x.in_flight == 0 for x in b.route_evidence.candidates)
        for i, x in enumerate(choices):
            holds[i].append(RequestState("", "POST", "", 0, worker=x.worker, selection=x))
    for r, rs in zip(routers, holds, strict=True):
        for s in rs:
            r.release(s)
        assert all(w.in_flight == w.reserved_prefill_tokens == w.reserved_decode_tokens == 0 for w in r.registry.states)


def test_replay_and_join_with_mock_transport():
    item = {
        "ordinal": 0,
        "at_ms": 0,
        "cohort": "measured",
        "episode": 1,
        "rank": 1,
        "epoch": 2,
        "requested": 64,
        "prompt": "synthetic",
    }

    def mock(req):
        assert req.headers["x-request-id"] == "pilot-00000"
        assert json.loads(req.content)["max_tokens"] == 64
        return httpx.Response(
            200,
            headers={"x-request-id": "pilot-00000", "x-worker-id": "replica-a"},
            content=(
                b'data: {"choices":[{"text":"a"}]}\n\n'
                b'data: {"usage":{"completion_tokens":64,"prompt_tokens":3264}}\n\ndata: [DONE]\n\n'
            ),
        )

    rows = asyncio.run(replay([item], "http://mock", "model", "pilot", transport=httpx.MockTransport(mock)))
    assert rows[0]["realized"] == 64 and rows[0]["outcome"] == "ok"
    reg = Registry([Worker(i, httpx.URL(f"http://{i}")) for i in ("replica-a", "replica-b")])
    for w in reg.states:
        reg.record_probe(w.worker.id, True, "test")
    r = Router(
        reg, "cost-aware", CacheView(["replica-a", "replica-b"], "lru", 768000), cost=COST, benchmark_diagnostics=True
    )
    sel = r.pick({"path": "/v1/completions"}, b'{"prompt":"synthetic","max_tokens":64}')
    log = {
        "msg": "request finished",
        "request_id": "pilot-00000",
        "outcome": "ok",
        "truncated": False,
        "worker": sel.worker.id,
        "policy": "cost-aware",
        "routing_duration_ms": 0.2,
        "route_evidence": asdict(sel.route_evidence),
    }
    assert joined(rows, [log])[0]["diversion"] == 0
    for invalid in ([], [log, log], [{**log, "request_id": "unexpected"}]):
        with pytest.raises(ValueError):
            joined(rows, invalid)
