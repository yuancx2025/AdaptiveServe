"""The simulator's Week 4 additions: open-loop arrivals, per-request output
lengths, goodput and the P4 workload. SIMULATED numbers throughout."""

from __future__ import annotations

import csv
from statistics import mean, pstdev

import pytest

from benchmarks import cache_sim
from benchmarks.cache_sim import (
    SCENARIOS,
    arrival_times,
    burst_times,
    compare_indexes,
    mixed_length_jobs,
    predict,
    shared_prefix_prompts,
    simulate,
    text,
    workload,
)
from benchmarks.prefix_workload import sequence
from gateway.cost import CostModel
from mockworker.prefix_cache import BYTES_PER_TOKEN

SIM_COST = CostModel(bytes_per_token=BYTES_PER_TOKEN)


def short_prompts(n: int, tokens: int = 128) -> list[bytes]:
    return [text("t", i, tokens) for i in range(n)]


def test_arrivals_are_seeded_poisson() -> None:
    times = arrival_times(4000, rate=10, seed=7)
    assert times == arrival_times(4000, rate=10, seed=7) != arrival_times(4000, rate=10, seed=8)
    assert times[0] == 0 and times == sorted(times)
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    assert mean(gaps) == pytest.approx(100, rel=0.05), "10 req/s is a gap of 100 ms on average"
    # Exponential gaps: the standard deviation equals the mean.
    assert pstdev(gaps) == pytest.approx(mean(gaps), rel=0.1)


@pytest.mark.parametrize("name", ["P1", "P2", "P3", "P4"])
def test_a_seed_gives_every_policy_the_same_round(name: str) -> None:
    assert workload(name, 50, seed=3) == workload(name, 50, seed=3) != workload(name, 50, seed=4)


def test_p4_has_mixed_lengths_and_no_shared_beginnings() -> None:
    prompts, outputs = mixed_length_jobs(2000, seed=1)
    tokens = [len(p) // BYTES_PER_TOKEN for p in prompts]
    assert 512 <= min(tokens) and max(tokens) <= 3584
    assert 64 <= min(outputs) and max(outputs) <= 448
    assert mean(tokens) == pytest.approx(2048, rel=0.03) and mean(outputs) == pytest.approx(256, rel=0.03)
    first_blocks = {p[: 64 * BYTES_PER_TOKEN] for p in prompts}
    assert len(first_blocks) == len(prompts), "no prompt shares even its first cache block"


def test_open_loop_below_capacity_keeps_up() -> None:
    """At 2 req/s two replicas are nearly idle: the run lasts as long as the
    arrivals do, and every request meets the SLOs."""
    r = simulate("least-request", short_prompts(100), 16, 0, rate=2, seed=1, slo_ttft_ms=1000, slo_tpot_ms=40)
    assert r["offered_req_s"] == 2
    assert r["req_s"] == pytest.approx(2, rel=0.15)
    assert r["good_share"] == 1 and r["p95_ttft"] < 100


def test_open_loop_overload_falls_behind_and_loses_goodput() -> None:
    """Far above capacity the queue grows without bound: an open-loop client
    does not slow down the way Week 3's closed-loop clients did."""
    prompts = short_prompts(400, tokens=2048)
    r = simulate("least-request", prompts, 256, 0, rate=200, seed=1, slo_ttft_ms=1000, slo_tpot_ms=40)
    assert r["req_s"] < 0.5 * 200
    assert r["p95_ttft"] > 5000
    assert r["goodput"] < 0.5 * r["req_s"]


def test_every_request_keeps_its_own_time_when_bursts_overlap(monkeypatch) -> None:
    """The order in which the requests are listed must not matter."""
    n, times = 160, burst_times(160, 10, 1, 8)
    order = sorted(range(n), key=times.__getitem__)
    assert order != list(range(n)), "with this seed some bursts overlap"
    prompts, outputs = shared_prefix_prompts([i // 8 for i in range(n)], 3072, 192), [1 + i % 60 for i in range(n)]
    chat = frozenset(range(0, n, 7))

    def run(numbers: list[int]) -> dict[str, float]:
        monkeypatch.setattr(cache_sim, "burst_times", lambda *_: [times[i] for i in numbers])
        unread = frozenset(at for at, i in enumerate(numbers) if i in chat)
        jobs = [prompts[i] for i in numbers], [outputs[i] for i in numbers]
        return simulate("cost-aware", *jobs, 0, rate=10, cost=SIM_COST, index="events/none", burst=8, chat=unread)

    assert run(list(range(n))) == run(order)


def test_each_request_generates_its_own_output_length() -> None:
    outputs = [4, 40, 400, 8] * 10
    r = simulate("cost-aware", short_prompts(40), outputs, 0, rate=5, seed=1, cost=SIM_COST)
    assert r["tok_s"] * r["seconds"] == pytest.approx(sum(outputs))


@pytest.mark.parametrize("policy", ["round-robin", "least-request", "prefix-aware", "prefix-hash", "cost-aware"])
@pytest.mark.parametrize("rate", [None, 30.0])
def test_every_run_ends_with_nothing_reserved(policy: str, rate: float | None) -> None:
    """simulate() asserts the work ledger is back to 0 at the end, which needs
    every release to free what its pick reserved, with mixed lengths."""
    prompts, outputs = mixed_length_jobs(60, seed=2, input_len=256, output_len=32)
    simulate(policy, prompts, outputs, 8, rate=rate, seed=2, cost=SIM_COST)


def test_goodput_counts_only_requests_within_both_slos() -> None:
    prompts = short_prompts(50)
    loose = simulate("least-request", prompts, 16, 4)
    assert loose["goodput"] == pytest.approx(loose["req_s"]) and loose["good_share"] == 1
    no_ttft = simulate("least-request", prompts, 16, 4, slo_ttft_ms=0)
    no_tpot = simulate("least-request", prompts, 16, 4, slo_tpot_ms=0)
    assert no_ttft["goodput"] == no_tpot["goodput"] == 0


def test_output_lengths_must_match_the_prompts() -> None:
    with pytest.raises(ValueError, match="one output length"):
        simulate("least-request", short_prompts(3), [8, 8], 1)
    with pytest.raises(ValueError, match="at least 1"):
        simulate("least-request", short_prompts(2), [8, 0], 1)


def test_cost_aware_follows_the_cache_like_prefix_aware_when_load_is_light() -> None:
    """Twenty prefixes that do not fit one worker's cache, at a rate both
    replicas handle easily: cost-aware keeps prefixes together."""
    prompts = shared_prefix_prompts(sequence(20, 0, 200, seed=1), 512, 64)
    runs = {
        p: simulate(p, prompts, 8, 0, cache_blocks=100, rate=10, seed=1, cost=SIM_COST)
        for p in ("least-request", "cost-aware")
    }
    assert runs["cost-aware"]["hit"] > runs["least-request"]["hit"] + 0.15


def test_predict_sweeps_queue_weights_and_writes_a_csv(tmp_path, capsys) -> None:
    out = tmp_path / "pred.csv"
    rows = predict(
        workloads=["P4"],
        policies=["least-request", "cost-aware"],
        rates=[3.0],
        concurrency=32,
        queue_weights=[0.1, 1.0],
        gaps=[8],
        seeds=1,
        requests=30,
        prefill_ms=0.051,
        cost=SIM_COST,
        slo_ttft_ms=1000,
        slo_tpot_ms=40,
        csv_path=out,
    )
    assert [(r["policy"], r["queue_weight"]) for r in rows] == [
        ("least-request", ""),
        ("cost-aware", 0.1),
        ("cost-aware", 1.0),
    ]
    with out.open(newline="") as f:
        written = list(csv.DictReader(f))
    assert [r["traffic"] for r in written] == ["rate3"] * 3
    assert "SIMULATED" in capsys.readouterr().out


# --- The gateway's index settings


def test_bursts_keep_the_average_rate() -> None:
    times = burst_times(4000, rate=10, seed=7, burst=8)
    assert times[:8] == [5.0 * i for i in range(8)]
    assert times[8] == arrival_times(500, rate=10 / 8, seed=7)[1]
    assert times[-1] / 4000 == pytest.approx(100, rel=0.1)
    assert burst_times(50, 10, 3, burst=1) == arrival_times(50, 10, 3)


def test_index_settings_differ_where_they_should(capsys) -> None:
    """The findings of docs/plans/kv-indexer.md on a small scale: guesses about
    requests in flight handle bursts, events handle what a guess cannot know."""
    t = compare_indexes(["P2", "B8", "P2-restart", "U30"], seeds=2, requests=400)
    v0, v2, v3 = "none/lru", "events/none", "events/in-flight"

    def hit(name: str, index: str) -> float:
        return t[name, index]["hit"]

    assert all(hit(name, "none/none") <= min(hit(name, v0), hit(name, v3)) for name, _ in t)
    assert hit("P2", v3) == pytest.approx(hit("P2", v0), abs=0.005), "a guess of the right size is as good"
    assert hit("B8", v2) < hit("B8", v3) - 0.05 and hit("B8", v3) == pytest.approx(hit("B8", v0), abs=0.005)
    assert hit("P2-restart", v3) > hit("P2-restart", v0) + 0.01, "a guess starts from nothing, a replay does not"
    assert t["U30", v3]["index_error"] < t["U30", v0]["index_error"], "chat evicts what the guess still has"
    out = capsys.readouterr().out
    assert out.startswith("SIMULATED") and all(name in out for name in SCENARIOS if name != "P3")


def test_an_index_that_hears_of_every_change_is_exact_when_nothing_overlaps() -> None:
    """One client that waits for each answer, and a cache that evicts all the
    time: the events of one request are in before the next is routed."""
    prompts = shared_prefix_prompts(sequence(30, 0.0, 200, seed=4), 512, 64)
    r = simulate("cost-aware", prompts, 2, 1, cache_blocks=60, cost=SIM_COST, index="events/none")
    assert r["index_error"] == 0 and 0 < r["hit"] < 1
    assert simulate("cost-aware", prompts, 2, 1, cache_blocks=60, cost=SIM_COST, index="none/none")["index_error"] > 0


# --- Week 5: a limit on the requests in flight


def test_a_limit_rejects_what_does_not_fit_and_saves_the_rest() -> None:
    """The overload from above. Every request is either answered or rejected,
    and a rejection is a miss, not a request that never was."""
    prompts, slo = short_prompts(400, tokens=2048), {"slo_ttft_ms": 1000, "slo_tpot_ms": 40}
    free = simulate("least-request", prompts, 64, 0, rate=40, seed=1, **slo)
    limited = simulate("least-request", prompts, 64, 0, rate=40, seed=1, max_in_flight=18, **slo)
    assert free["rejected"] == 0 and 0.2 < limited["rejected"] < 0.8
    answered = limited["req_s"] * limited["seconds"]
    assert answered == pytest.approx(400 * (1 - limited["rejected"]))
    assert limited["good_share"] <= 1 - limited["rejected"]
    assert limited["good_share"] > 2 * free["good_share"]
    assert limited["p95_ttft"] < free["p95_ttft"] / 5


def test_a_limit_that_is_never_reached_changes_nothing() -> None:
    args = ("cost-aware", *workload("P2", 300, seed=1), 0)
    assert simulate(*args, rate=5, seed=1, max_in_flight=300) == simulate(*args, rate=5, seed=1)


def test_a_shared_prefix_spills_to_the_quiet_worker() -> None:
    """With no load term, only the limit moves a request off the cache."""
    prompts = shared_prefix_prompts([0] * 300, 3072, 192)
    cost = CostModel(queue_weight=0, bytes_per_token=BYTES_PER_TOKEN)
    r = simulate("cost-aware", prompts, 64, 0, rate=15, seed=1, cost=cost, max_in_flight=4)
    assert r["spill"] > 0


def test_results_after_the_warm_up_cover_only_later_requests() -> None:
    args = ("cost-aware", *workload("P2", 600, seed=1), 0)
    kw = {"rate": 13, "seed": 1, "slo_ttft_ms": 200, "slo_tpot_ms": 40}
    r = simulate(*args, **kw)
    assert (r["good_share_after"], r["p95_ttft_after"]) == (r["good_share"], r["p95_ttft"]), "no warm-up: everything"
    warm = simulate(*args, warmup_ms=30_000, **kw)
    assert warm["good_share"] == r["good_share"]
    assert warm["good_share_after"] > r["good_share"], "the cold start is where the misses are"
    assert warm["p95_ttft_after"] < r["p95_ttft"]


def test_a_limit_needs_open_loop_arrivals() -> None:
    with pytest.raises(ValueError, match="needs a rate"):
        simulate("round-robin", short_prompts(4), 4, 2, max_in_flight=1)
