from __future__ import annotations

import csv
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.week4_report import after_warmup

SCRIPT = Path(__file__).resolve().parents[2] / "benchmarks" / "summarize.py"
COMPLETE = {"num_prompts": 20, "completed": 20, "total_input_tokens": 10240, "total_output_tokens": 2560}


def summarize(results: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), str(results), *args], capture_output=True, text=True)


def write_runs(tmp_path: Path, **runs: dict) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    for name, data in runs.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(data))
    return tmp_path


def test_complete_run_passes_and_reports_tokens_per_request(tmp_path: Path) -> None:
    r = summarize(write_runs(tmp_path, ttft_in512=COMPLETE, warmup={"completed": 1}), "--expect-output-len", "128")
    assert r.returncode == 0, r.stderr
    rows = list(csv.DictReader(io.StringIO(r.stdout)))
    assert [row["name"] for row in rows] == ["ttft_in512"], "the warm-up is not a result"
    assert (rows[0]["mean_input_tokens"], rows[0]["mean_output_tokens"]) == ("512.0", "128.0")


@pytest.mark.parametrize(
    ("data", "args", "problem"),
    [
        ({**COMPLETE, "completed": 18, "total_output_tokens": 2304}, [], "only 18 of 20 requests completed"),
        ({**COMPLETE, "failed": 2}, [], "2 requests failed"),
        ({**COMPLETE, "total_output_tokens": 640}, ["--expect-output-len", "128"], "32.0 output tokens per request"),
    ],
    ids=["incomplete", "failed", "short_outputs"],
)
def test_run_that_measured_the_wrong_thing_fails(tmp_path: Path, data: dict, args: list[str], problem: str) -> None:
    r = summarize(write_runs(tmp_path, conc_c4=data, conc_c1=COMPLETE), *args)
    assert r.returncode == 1
    assert f"INCOMPLETE: conc_c4: {problem}" in r.stderr
    assert "conc_c1" not in r.stderr


def test_missing_keys_warn_instead_of_failing(tmp_path: Path) -> None:
    r = summarize(write_runs(tmp_path, old_vllm={"completed": 20}), "--expect-output-len", "128")
    assert r.returncode == 0
    assert "completeness not checked" in r.stderr and "output length not checked" in r.stderr


def worker(wid: str, in_flight: int = 0, transitions: int = 1, **outcomes: int) -> dict:
    return {"id": wid, "health": "up", "in_flight": in_flight, "transitions": transitions, "outcomes": outcomes}


def write_routes(tmp_path: Path, name: str, before: list[dict], after: list[dict]) -> Path:
    routes = tmp_path / "routes"
    routes.mkdir(exist_ok=True)
    for side, workers in (("before", before), ("after", after)):
        (routes / f"{name}-{side}.json").write_text(json.dumps({"policy": "round-robin", "workers": workers}))
    return routes


def test_routes_count_requests_per_worker(tmp_path: Path) -> None:
    results = write_runs(tmp_path / "results", B_c8_r1=COMPLETE, A_c8_r1=COMPLETE, warmup_B_r1={"completed": 1})
    write_routes(tmp_path, "A_c8_r1", [worker("a", ok=5)], [worker("a", ok=26)])
    routes = write_routes(
        tmp_path, "B_c8_r1", [worker("a", ok=26), worker("b", ok=5)], [worker("a", ok=37), worker("b", ok=15)]
    )
    r = summarize(results, "--routes", str(routes))
    assert r.returncode == 0, r.stderr
    rows = {row["name"]: row for row in csv.DictReader(io.StringIO(r.stdout))}
    assert list(rows) == ["A_c8_r1", "B_c8_r1"], "warm-ups are not results"
    assert (rows["A_c8_r1"]["routed_a"], rows["A_c8_r1"]["routed_b"]) == ("21", "")
    assert (rows["B_c8_r1"]["routed_a"], rows["B_c8_r1"]["routed_b"]) == ("11", "10")


@pytest.mark.parametrize(
    ("after", "problem"),
    [
        ([worker("a", ok=26), worker("b", transitions=3, ok=10)], "b health transitions during the run: 2"),
        ([worker("a", in_flight=1, ok=25), worker("b", ok=10)], "a requests in flight at the end: 1"),
        (
            [worker("a", ok=24, upstream_error=1, no_worker=1), worker("b", ok=10)],
            "gateway outcomes other than ok: no_worker=1, upstream_error=1",
        ),
        ([worker("a", ok=26)], "workers changed during the run: ['a', 'b'] -> ['a']"),
    ],
    ids=["health_change", "in_flight_at_end", "not_ok_outcomes", "worker_set_changed"],
)
def test_routes_reject_a_disturbed_run(tmp_path: Path, after: list[dict], problem: str) -> None:
    results = write_runs(tmp_path / "results", B_c8_r1=COMPLETE)
    routes = write_routes(tmp_path, "B_c8_r1", [worker("a", ok=5), worker("b", ok=0)], after)
    r = summarize(results, "--routes", str(routes))
    assert r.returncode == 1
    assert f"INCOMPLETE: B_c8_r1: {problem}" in r.stderr


def test_drills_are_reported_not_rejected(tmp_path: Path) -> None:
    killed = {**COMPLETE, "completed": 17, "failed": 3}
    results = write_runs(tmp_path / "results", drill_kill=killed)
    routes = write_routes(
        tmp_path, "drill_kill", [worker("a"), worker("b")], [worker("a", ok=12), worker("b", transitions=2, ok=5)]
    )
    r = summarize(results, "--routes", str(routes))
    assert r.returncode == 0, r.stderr
    assert "DRILL: drill_kill: 3 requests failed" in r.stderr
    assert "DRILL: drill_kill: b health transitions during the run: 1" in r.stderr
    assert "INCOMPLETE" not in r.stderr


def test_run_without_route_snapshots_warns(tmp_path: Path) -> None:
    results = write_runs(tmp_path / "results", B_c8_r1=COMPLETE)
    (tmp_path / "routes").mkdir()
    r = summarize(results, "--routes", str(tmp_path / "routes"))
    assert r.returncode == 0
    assert "warning: B_c8_r1: no route snapshots: routing not checked" in r.stderr


def expected_runs(tmp_path: Path, data: str) -> Path:
    plan = tmp_path / "expected-results.csv"
    plan.write_text("name,num_prompts\n" + data)
    return plan


def test_planned_runs_validate_using_prompt_counts_from_the_plan(tmp_path: Path) -> None:
    result = {key: value for key, value in COMPLETE.items() if key != "num_prompts"}
    results = write_runs(tmp_path / "results", B_c8_r1=result)
    routes = write_routes(tmp_path, "B_c8_r1", [worker("a")], [worker("a", ok=21)])
    plan = expected_runs(tmp_path, "B_c8_r1,20\n")
    r = summarize(results, "--routes", str(routes), "--expected-runs", str(plan), "--expect-output-len", "128")
    assert r.returncode == 0, r.stderr
    assert r.stderr == ""


def test_planned_runs_reject_missing_cells_snapshots_and_bad_totals(tmp_path: Path) -> None:
    results = write_runs(tmp_path / "results", missing_routes=COMPLETE, wrong_count={**COMPLETE, "completed": 18})
    routes = write_routes(tmp_path, "wrong_count", [worker("a")], [worker("a", ok=12)])
    plan = expected_runs(tmp_path, "missing_result,20\nmissing_routes,20\nwrong_count,20\n")
    r = summarize(results, "--routes", str(routes), "--expected-runs", str(plan))
    assert r.returncode == 1
    assert "INCOMPLETE: missing_result: no result JSON" in r.stderr
    assert "INCOMPLETE: missing_routes: no route snapshots" in r.stderr
    assert "INCOMPLETE: wrong_count: expected 20 completions, got 18" in r.stderr
    assert "INCOMPLETE: wrong_count: gateway recorded fewer than 20 routed requests" in r.stderr


# --- Predicted and counted cache hits (Week 3)


def cached_worker(wid: str, prompt: int, matched: int, queried: int, hit: int, **reasons: int) -> dict:
    return {
        **worker(wid, ok=prompt // 100),
        "prefix": {"prompt_bytes": prompt, "matched_bytes": matched, "indexed_blocks": 1, "reasons": reasons},
        "engine_cache": {"query_tokens": queried, "hit_tokens": hit},
    }


def cache_run(tmp_path: Path, hit: int) -> tuple[dict[str, str], str]:
    """One run on worker a (worker b idle) in which the gateway predicted an
    80% share of cached prompt. Returns the summary row and the warnings."""
    results = write_runs(tmp_path / "results", P2_r1=COMPLETE)
    routes = write_routes(
        tmp_path,
        "P2_r1",
        [cached_worker("a", 500, 100, 90, 10, load=1), cached_worker("b", 0, 0, 7, 0)],
        [cached_worker("a", 2500, 1700, 590, 10 + hit, load=3, affinity=18), cached_worker("b", 0, 0, 7, 0)],
    )
    r = summarize(results, "--routes", str(routes))
    assert r.returncode == 0, r.stderr
    return next(csv.DictReader(io.StringIO(r.stdout))), r.stderr


def test_cache_shares_cover_only_the_run(tmp_path: Path) -> None:
    row, err = cache_run(tmp_path, hit=390)
    assert (row["predicted_hit_a"], row["counted_hit_a"]) == ("0.8", "0.78")
    assert (row["reason_affinity"], row["reason_load"]) == ("18", "2")
    assert "predicted_hit_b" not in row, "b served nothing"
    assert err == ""


def test_a_wrong_cache_prediction_warns_but_keeps_the_run(tmp_path: Path) -> None:
    _, err = cache_run(tmp_path, hit=300)
    assert "warning: P2_r1: a: predicted 80.0% cached, vLLM counted 60.0%" in err


def test_no_cache_columns_without_an_index(tmp_path: Path) -> None:
    results = write_runs(tmp_path / "results", B_c8_r1=COMPLETE)
    routes = write_routes(tmp_path, "B_c8_r1", [worker("a", ok=5)], [worker("a", ok=25)])
    r = summarize(results, "--routes", str(routes))
    assert "hit" not in r.stdout and "reason" not in r.stdout


def test_open_loop_rates_and_sampled_work(tmp_path: Path) -> None:
    results = write_runs(
        tmp_path / "results",
        pilot={
            **COMPLETE,
            "duration": 5,
            "request_rate": 5,
            "request_goodput": 3,
            "max_concurrency": None,
            "start_times": [100, 104],
        },
    )
    plan = tmp_path / "expected.csv"
    plan.write_text("name,num_prompts,offered_rate,expect_output_len\npilot,20,5,128\n")
    events = tmp_path / "events.csv"
    events.write_text("unix_time,event,detail\n100,run_start,pilot\n105,run_end,pilot\n")
    samples = tmp_path / "route-samples.csv"
    samples.write_text(
        "unix_time,worker,reserved_prefill_tokens,reserved_decode_tokens\n"
        "99,a,999,999\n101,a,100,20\n102,a,50,30\n103,b,80,25\n"
    )
    (tmp_path / "gateway-cpu-pilot.csv").write_text(
        "unix_time,cpu_percent,rss_kib\n99,99,1000\n101,10,1000\n103,35,1000\n"
    )
    r = summarize(results, "--expected-runs", str(plan), "--events", str(events), "--route-samples", str(samples))
    assert r.returncode == 0, r.stderr
    row = next(csv.DictReader(io.StringIO(r.stdout)))
    assert float(row["achieved_over_offered"]) == 0.8
    assert float(row["goodput_share"]) == 0.75
    assert float(row["client_span_over_offer_window"]) == 1
    assert float(row["peak_reserved_prefill_tokens_a"]) == 100
    assert float(row["peak_reserved_decode_tokens_a"]) == 30
    assert float(row["gateway_cpu_p95_percent"]) == 35


def test_open_loop_rejects_wrong_rate_missing_goodput_and_live_reservation(tmp_path: Path) -> None:
    results = write_runs(tmp_path / "results", pilot={**COMPLETE, "request_rate": 4, "max_concurrency": 2})
    routes = write_routes(tmp_path, "pilot", [worker("a")], [{**worker("a", ok=20), "reserved_prefill_tokens": 10}])
    plan = tmp_path / "expected.csv"
    plan.write_text("name,num_prompts,offered_rate\npilot,20,5\n")
    r = summarize(results, "--expected-runs", str(plan), "--routes", str(routes))
    assert r.returncode == 1
    assert "reported request rate differs from plan" in r.stderr
    assert "open-loop run unexpectedly had max_concurrency" in r.stderr
    assert "open-loop run missing request_goodput" in r.stderr
    assert "a reserved_prefill_tokens at the end: 10" in r.stderr


# --- Week 5: rejections, and the requests after the warm-up


def limited_run(
    tmp_path: Path,
    *,
    rejected: int = 5,
    broken: int = 0,
    counted: int | None = None,
    gateway_limit: int = 18,
    in_flight: int = 18,
    declared: str = "18",
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    """20 requests, of which `rejected` got a 429 and `broken` failed otherwise.
    The gateway says it rejected `counted` (default: as many as the client saw)."""
    ok = 20 - rejected - broken
    errors = [""] * ok + ["Too Many Requests"] * rejected + ["Bad Gateway"] * broken
    data = {
        **COMPLETE,
        "completed": ok,
        "failed": rejected + broken,
        "total_output_tokens": ok * 128,
        "duration": 5,
        "request_rate": 4,
        "request_goodput": 2,
        "errors": errors,
        "start_times": [100 + i / 4 for i in range(20)],
    }
    results = write_runs(tmp_path / "results", cell=data)
    routes = write_routes(tmp_path, "cell", [worker("a")], [worker("a", ok=ok)])
    for side, total in (("before", 3), ("after", 3 + (rejected if counted is None else counted))):
        path = routes / f"cell-{side}.json"
        snapshot = json.loads(path.read_text())
        if gateway_limit:
            snapshot["admission"] = {"max_in_flight": gateway_limit, "rejected": total}
        path.write_text(json.dumps(snapshot))
    plan = tmp_path / "expected.csv"
    plan.write_text(f"name,num_prompts,offered_rate,expect_output_len,max_in_flight\ncell,20,4,128,{declared}\n")
    events, samples = tmp_path / "events.csv", tmp_path / "route-samples.csv"
    events.write_text("unix_time,event,detail\n100,run_start,cell\n105,run_end,cell\n")
    samples.write_text(f"unix_time,worker,gw_in_flight\n99,a,40\n101,a,{in_flight}\n102,a,7\n")
    r = summarize(
        results, "--routes", str(routes), "--expected-runs", str(plan), "--events", str(events),
        "--route-samples", str(samples),
    )  # fmt: skip
    return r, next(csv.DictReader(io.StringIO(r.stdout)))


def test_declared_rejections_are_a_result_not_a_failure(tmp_path: Path) -> None:
    r, row = limited_run(tmp_path)
    assert (r.returncode, r.stderr) == (0, "")
    assert (row["completed"], row["rejected"], row["max_in_flight"]) == ("15", "5", "18")
    assert float(row["peak_gw_in_flight_a"]) == 18, "the sample before the run does not count"


@pytest.mark.parametrize(
    ("run", "problem"),
    [
        ({"declared": ""}, "expected 20 completions, got 15"),
        ({"broken": 1}, "1 requests failed"),
        ({"broken": 1}, "expected 20 completions, got 14 and 5 rejections"),
        ({"counted": 4}, "the gateway rejected 4 requests, the client saw 5"),
        ({"rejected": 0, "counted": 2}, "the gateway rejected 2 requests, the client saw 0"),
        ({"in_flight": 19}, "peak_gw_in_flight_a was 19, over the limit of 18"),
        ({"gateway_limit": 0}, "the plan says a limit of 18, the gateway had None"),
        ({"gateway_limit": 20}, "the plan says a limit of 18, the gateway had 20"),
    ],
)
def test_a_limit_does_not_excuse_anything_else(tmp_path: Path, run: dict, problem: str) -> None:
    r, _ = limited_run(tmp_path, **run)
    assert r.returncode == 1
    assert f"INCOMPLETE: cell: {problem}" in r.stderr


def test_after_the_warm_up_a_rejection_is_a_miss(tmp_path: Path) -> None:
    """Six requests, one per second. The first two are cold and slow. Of the
    other four, one is good, one late, one too slow per token, one rejected."""
    data = {
        "num_prompts": 6,
        "completed": 5,
        "start_times": [10, 11, 12, 13, 14, 15],
        "ttfts": [9, 9, 0.5, 1.5, 0.5, 0],
        "latencies": [10, 10, 1.5, 2.5, 5.5, 0],
        "output_lens": [101, 101, 101, 101, 101, 0],
        "errors": ["", "", "", "", "", "Too Many Requests"],
    }
    r = summarize(write_runs(tmp_path, cell=data), "--warmup-seconds", "2")
    row = next(csv.DictReader(io.StringIO(r.stdout)))
    assert float(row["slo_share_after"]) == 0.25
    assert float(row["p95_ttft_after_ms"]) == pytest.approx(1400)  # of 500, 1500 and 500


def test_the_warm_up_statistics_agree_with_the_week_4_report(tmp_path: Path) -> None:
    """Written twice, because summarize.py is one file that runs anywhere.
    This is GPU evidence, on which the two must not differ."""
    raw = SCRIPT.parents[1] / "experiments/raw/w4-main-principal/results/P2_cost-aware_rate13_r1.json"
    data = json.loads(raw.read_text())
    r = summarize(write_runs(tmp_path, cell=data), "--warmup-seconds", "30")
    row = next(csv.DictReader(io.StringIO(r.stdout)))
    want = after_warmup(data, 30)
    assert float(row["slo_share_after"]) * 100 == pytest.approx(want["good_pct"], abs=0.01)
    assert float(row["p95_ttft_after_ms"]) == pytest.approx(want["p95_ttft_ms"], abs=0.01)
