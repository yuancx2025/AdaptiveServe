"""The Week 4 report generator: the statistics it computes, and what it writes.

Expected values are worked out by hand from the small fixtures. The last tests
run the generator on the committed evidence and compare with the committed
tables, so a change to either one shows up here.
"""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.week4_report import (
    after_warmup,
    cold_start_share,
    median_ttft_by_window,
    p95_ttft_by_output_band,
    paired_differences,
    percentile,
    route_reasons,
)

ROOT = Path(__file__).resolve().parents[2]
COMMITTED = ROOT / "docs" / "reports" / "week4"
COMMIT = "527f7dd786b548c14699196ab756d91796cf74c0"


def bench_result(*requests: dict, duration: float = 100.0) -> dict:
    """A `vllm bench serve --save-detailed` JSON. Send times start at an arbitrary clock value."""
    rows = [{"sent": 0.0, "ttft": 0.1, "latency": 1.0, "tokens": 101, "error": "", **r} for r in requests]
    return {
        "duration": duration,
        "start_times": [5000.0 + r["sent"] for r in rows],
        "ttfts": [r["ttft"] for r in rows],
        "latencies": [r["latency"] for r in rows],
        "output_lens": [r["tokens"] for r in rows],
        "errors": [r["error"] for r in rows],
    }


# Two slow requests while the caches are cold, then three fast ones.
COLD_START = bench_result(
    {"sent": 0, "ttft": 3.0, "latency": 4.0},
    {"sent": 10, "ttft": 2.0, "latency": 3.0},
    {"sent": 30, "ttft": 0.1, "latency": 1.1},
    {"sent": 50, "ttft": 0.2, "latency": 1.2},
    {"sent": 70, "ttft": 0.3, "latency": 1.3},
)


@pytest.mark.parametrize(
    ("values", "q", "expected"),
    [([10, 20, 30, 40, 50], 95, 48), ([50, 10, 40, 20, 30], 50, 30), ([7], 95, 7), ([1, 2], 100, 2)],
)
def test_percentile_interpolates_between_ranks(values: list[float], q: float, expected: float) -> None:
    assert percentile(values, q) == pytest.approx(expected)


def test_cutoff_zero_describes_the_whole_run() -> None:
    s = after_warmup(COLD_START, 0)
    assert s["sent"] == 5
    assert s["p95_ttft_ms"] == pytest.approx(2800)  # 0.8 of the way between 2,000 and 3,000
    assert s["goodput"] == pytest.approx(3 / 100)
    assert s["good_pct"] == pytest.approx(60)
    assert s["mean_in_flight"] == pytest.approx(10.6 / 100)


def test_cutoff_drops_earlier_requests_and_their_time() -> None:
    s = after_warmup(COLD_START, 30)
    assert s["sent"] == 3, "a request sent exactly at the cutoff is kept"
    assert s["p50_ttft_ms"] == pytest.approx(200)
    assert s["p95_ttft_ms"] == pytest.approx(290)
    assert s["goodput"] == pytest.approx(3 / 70)
    assert s["mean_latency_s"] == pytest.approx(1.2)


@pytest.mark.parametrize(
    ("request_", "good"),
    [
        ({"ttft": 1.0, "latency": 5.0, "tokens": 101}, True),  # exactly 1,000 ms and 40 ms per token
        ({"ttft": 1.01, "latency": 2.0}, False),
        ({"ttft": 0.5, "latency": 4.6, "tokens": 101}, False),  # 41 ms per token
        ({"ttft": 0.5, "latency": 9.0, "tokens": 1}, True),  # one token has no time per token
    ],
    ids=["at_both_limits", "slow_first_token", "slow_stream", "one_token"],
)
def test_goodput_needs_both_limits(request_: dict, good: bool) -> None:
    assert after_warmup(bench_result(request_), 0)["good_pct"] == (100 if good else 0)


def test_limits_can_be_changed() -> None:
    result = bench_result({"ttft": 0.5, "latency": 1.5})
    assert after_warmup(result, 0, ttft_slo_ms=400)["good_pct"] == 0
    assert after_warmup(result, 0, tpot_slo_ms=9)["good_pct"] == 0


def test_failed_request_is_neither_fast_nor_good() -> None:
    result = bench_result({"ttft": 0.2}, {"ttft": 0.0, "latency": 0.0, "tokens": 0, "error": "429"})
    s = after_warmup(result, 0)
    assert s["p50_ttft_ms"] == pytest.approx(200)
    assert (s["sent"], s["good_pct"]) == (2, 50)


@pytest.mark.parametrize("cutoff", [71, 500, -1])
def test_unusable_cutoff_is_an_error(cutoff: float) -> None:
    with pytest.raises(ValueError):
        after_warmup(COLD_START, cutoff)


def test_cold_start_share_counts_slow_requests_on_each_side_of_the_cutoff() -> None:
    assert cold_start_share(COLD_START, 10, 1000) == {"slow": 2, "slow_cold": 1, "last_slow_sent_s": 10}
    assert cold_start_share(COLD_START, 30, 1000)["slow_cold"] == 2
    assert cold_start_share(COLD_START, 30, 5000) == {"slow": 0, "slow_cold": 0, "last_slow_sent_s": None}


def snapshot(*reasons: dict[str, int]) -> dict:
    return {"workers": [{"id": f"replica-{i}", "prefix": {"reasons": r}} for i, r in enumerate(reasons)]}


def test_route_reasons_leave_out_requests_from_before_the_cell() -> None:
    before = snapshot({"no_match": 5}, {"no_match": 5, "load": 2})
    after = snapshot({"no_match": 45, "affinity": 700, "load": 8}, {"no_match": 45, "affinity": 750, "load": 12})
    counts = route_reasons(before, after)
    assert (counts["load"], counts["no_match"], counts["affinity"]) == (18, 80, 1450)


def test_policy_without_an_index_diverts_nothing() -> None:
    assert route_reasons(snapshot({}, {}), snapshot({}, {}))["load"] == 0


def test_paired_differences_keep_round_order_and_sign() -> None:
    assert paired_differences([90, 220], [100, 200], relative=True) == pytest.approx([-10, 10])
    assert paired_differences([1.5, 2.0], [1.0, 2.5], relative=False) == pytest.approx([0.5, -0.5])
    with pytest.raises(ValueError):
        paired_differences([1.0, 2.0], [1.0], relative=False)


def test_p4_breakdowns_split_at_their_edges() -> None:
    lengths = (64, 191, 192, 319, 320, 448)
    result = bench_result(*({"tokens": n, "ttft": n / 1000} for n in lengths))
    # 95% of the way from the shortest to the longest length in each band
    assert p95_ttft_by_output_band(result) == pytest.approx([184.65, 312.65, 441.6])
    result = bench_result({"ttft": 1}, {"sent": 29.9, "ttft": 3}, {"sent": 30, "ttft": 5}, {"sent": 95, "ttft": 7})
    assert median_ttft_by_window(result) == {0: 2000, 1: 5000, 3: 7000}


def report(output: Path, runs: list[Path], *args: str) -> subprocess.CompletedProcess[str]:
    fixed = {
        "--output": output,
        "--predictions-dir": ROOT / "experiments" / "predictions" / "week4",
        "--job-status": COMMITTED / "gate-states.txt",
        "--commit": COMMIT,
    }
    argv = [str(x) for x in (*runs, *(part for pair in fixed.items() for part in pair), *args)]
    script = ROOT / "benchmarks" / "week4_report.py"
    return subprocess.run([sys.executable, str(script), *argv], capture_output=True, text=True)


def read_rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def write_rows(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def partial_run(tmp_path: Path) -> Path:
    """Two rounds of one P4 policy, 20 requests each: far from the full matrix."""
    run = tmp_path / "run"
    for folder in ("results", "routes"):
        (run / folder).mkdir(parents=True)
    names = ["P4_cost-aware_rate5_r1", "P4_cost-aware_rate5_r2"]
    params = {"alpha": 0.1, "beta_p": 0.07256, "beta_d": 1.27, "ttft_slo_ms": 1000, "tpot_slo_ms": 40, "seed": 1}
    params |= {"requests": 1600, "load_gap": 8, "burstiness": 1}
    params["policies"] = "round-robin least-request prefix-aware cost-aware"
    manifest = {"git": {"commit": COMMIT, "dirty": False}, "params": params, "gpus": [{"name": "RTX PRO 6000"}] * 2}
    (run / "manifest.json").write_text(json.dumps(manifest))
    write_rows(run / "placement.csv", [{"gpu_uuid": "a"}, {"gpu_uuid": "b"}])
    write_rows(run / "kv-capacity.csv", [{"kv_cache_tokens": 192000}] * 2)
    write_rows(run / "expected-results.csv", [{"name": n} for n in names])
    write_rows(run / "events.csv", [{"event": e, "detail": n} for n in names for e in ("run_start", "run_end")])
    shared = {"achieved_rate": 5, "achieved_over_offered": 1, "client_span_over_offer_window": 1, "p95_tpot_ms": 20}
    shared |= {"median_ttft_ms": 50, "goodput_share": 0.5, "gateway_cpu_peak_percent": 10}
    measured = [{"p95_ttft_ms": 100, "request_goodput": 1}, {"p95_ttft_ms": 300, "request_goodput": 2}]
    write_rows(run / "summary.csv", [{"name": n, **shared, **m} for n, m in zip(names, measured, strict=True)])
    idle = {"in_flight": 0, "reserved_prefill_tokens": 0, "reserved_decode_tokens": 0, "health": "up", "transitions": 1}
    for name, first in zip(names, (1.0, 1.5), strict=True):
        # Every request is in the 64-159 token band. Pooled latencies are 1, 1.5, 2, ... 20.5 s.
        result = bench_result(*({"sent": i, "latency": first + i, "tokens": 100} for i in range(20)))
        result |= {"completed": 1600, "failed": 0, "request_rate": 5, "burstiness": 1, "max_concurrency": None}
        result["input_lens"] = [2048] * 20
        (run / "results" / f"{name}.json").write_text(json.dumps(result))
        for stage, tokens in (("before", 0), ("after", 1000)):
            cache = {"query_tokens": tokens, "hit_tokens": tokens / 4}
            workers = [
                {"id": f"replica-{x}", **idle, "outcomes": {}, "prefix": {"reasons": {}}, "engine_cache": cache}
                for x in "ab"
            ]
            state = {"policy": "cost-aware", "workers": workers}
            (run / "routes" / f"{name}-{stage}.json").write_text(json.dumps(state))
    return run


def test_incomplete_matrix_still_averages_rounds_but_fails(tmp_path: Path, partial_run: Path) -> None:
    out = tmp_path / "out"
    r = report(out, [partial_run], "--warmup-seconds", "5")
    assert r.returncode == 1, r.stderr
    [row] = read_rows(out / "aggregate.csv")
    assert (row["policy"], row["rounds"]) == ("cost-aware", "2")
    assert float(row["p95_ttft_ms"]) == 200, "the mean of the rounds' own percentiles"
    assert float(row["goodput"]) == 1.5
    assert float(row["hit_pct"]) == 25
    # The 38th of 40 pooled latencies (nearest rank, not interpolated).
    assert "<title>cost-aware: 19500.000</title>" in (out / "p4-output-bands.svg").read_text()
    assert "INCOMPLETE / FAILED AUDIT" in (out / "04-cost-routing.md").read_text()
    assert not list(out.glob("post-hoc*")), "no post-hoc tables from a failed audit"


@pytest.fixture(scope="module")
def regenerated(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("week4")
    runs = [ROOT / "experiments" / "raw" / f"w4-main-{part}" for part in ("principal", "moderate", "controls-retry")]
    r = report(out, runs, "--warmup-seconds", "30")
    assert r.returncode == 0, r.stdout + r.stderr
    return out


def test_committed_tables_are_what_the_generator_writes(regenerated: Path) -> None:
    written = {p.name for p in regenerated.iterdir()} - {"04-cost-routing.md"}  # the report itself is edited by hand
    assert {"aggregate.csv", "main-summary.csv", "post-hoc.md", "post-hoc-cells.csv"} <= written
    differ = [name for name in sorted(written) if (regenerated / name).read_bytes() != (COMMITTED / name).read_bytes()]
    assert not differ


def test_cutoff_zero_matches_vllm_in_every_cell(regenerated: Path) -> None:
    """main-summary.csv holds the statistics vLLM computed; ours come from the per-request arrays."""
    key = ("workload", "rate", "policy", "round")
    ours = {tuple(r[k] for k in key): r for r in read_rows(regenerated / "post-hoc-cells.csv") if r["cutoff_s"] == "0"}
    theirs = read_rows(regenerated / "main-summary.csv")
    assert len(theirs) == len(ours) == 52
    for row in theirs:
        mine = ours[tuple(row[k] for k in key)]
        for name in ("p50_ttft_ms", "p95_ttft_ms", "goodput", "good_pct"):
            assert float(mine[name]) == pytest.approx(float(row[name]), rel=1e-6), (row, name)
