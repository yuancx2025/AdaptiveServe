from __future__ import annotations

import json
import random
from bisect import bisect_right
from pathlib import Path

import pytest

from benchmarks.replay_metrics import openmetrics

BEGIN = 1_700_000_000.0
CLOCK = 1_699_000_000.0  # what the client's clock has to be moved by
RUNS = ("P2_round-robin_rate10_r1", "P2_cost-aware_rate10_r1")


def write_run(path: Path) -> list[tuple[float, float]]:
    """A made-up job with two runs. Returns each request's true finish and time to first token."""
    rng = random.Random(1)
    events, spans, truth = ["unix_time,event,detail"], [], []
    (path / "results").mkdir()
    for i, name in enumerate(RUNS):
        begin = BEGIN + i * 60
        starts = [begin + 12 + rng.random() * 30 for _ in range(300)]
        ttfts = [rng.choice((0.05, 1.0, 1.7)) for _ in starts]
        latencies = [ttft + rng.uniform(0.5, 2) for ttft in ttfts]
        starts, ttfts, latencies = [*starts, begin + 46], [*ttfts, 0.05], [*latencies, 4.3]  # ends after the last tick
        spans += [(start, start + latency) for start, latency in zip(starts, latencies, strict=True)]
        truth += [(start + latency, ttft) for start, latency, ttft in zip(starts, latencies, ttfts, strict=True)]
        times = {"start_times": [s - CLOCK for s in starts], "ttfts": ttfts, "latencies": latencies}
        (path / "results" / f"{name}.json").write_text(json.dumps({"failed": 0, **times}))
        events += [f"{begin},gateway_start,{name}", f"{begin + 2},run_start,{name}", f"{begin + 50.5},run_end,{name}"]
        events.append(f"{begin + 51},gateway_stop,")
    rows = [
        "unix_time,worker,health,gw_in_flight,running,waiting,kv_usage,reserved_prefill_tokens,reserved_decode_tokens"
    ]
    for t in (BEGIN + i * 60 + s for i in range(len(RUNS)) for s in range(1, 51)):
        open_now = sum(start <= t < end for start, end in spans)
        rows.append(f"{t},replica-a,up,{open_now - open_now // 2},3,1,0.1,640,64")
        rows.append(f"{t},replica-b,down,{open_now // 2},,,,0,0")  # vLLM did not answer
    (path / "events.csv").write_text("\n".join(events) + "\n")
    (path / "route-samples.csv").write_text("\n".join(rows) + "\n")
    return truth


def series(lines: list[str]) -> dict[str, list[tuple[float, float]]]:
    out: dict[str, list[tuple[float, float]]] = {}
    for line in lines:
        if not line.startswith("#"):
            name, value, t = line.rsplit(" ", 2)
            out.setdefault(name, []).append((float(t), float(value)))
    return out


@pytest.fixture
def replay(tmp_path: Path) -> tuple[list[tuple[float, float]], list[str]]:
    truth = write_run(tmp_path)
    return truth, list(openmetrics(tmp_path))


def test_requests_are_counted_when_they_really_finished(replay) -> None:
    truth, lines = replay
    finishes = sorted(finish for finish, _ in truth)
    counted = series(lines)['adaptiveserve_requests_total{endpoint="completions",outcome="ok"}']
    for t, value in counted:  # the client's clock is recovered to 0.2 s
        assert bisect_right(finishes, t - 0.2) <= value <= bisect_right(finishes, t + 0.2)
    assert counted[-1][1] == len(truth)


def test_the_histogram_holds_every_request_and_never_decreases(replay) -> None:
    truth, lines = replay
    found = series(lines)
    counters = {
        n: [v for _, v in s] for n, s in found.items() if n.startswith(("adaptiveserve_requests", "adaptiveserve_ttfb"))
    }
    assert all(values == sorted(values) for values in counters.values())
    last = {name: values[-1] for name, values in counters.items()}
    assert last['adaptiveserve_ttfb_seconds_bucket{le="1.0"}'] == sum(ttft <= 1 for _, ttft in truth)
    assert (
        last['adaptiveserve_ttfb_seconds_bucket{le="+Inf"}'] == last["adaptiveserve_ttfb_seconds_count{}"] == len(truth)
    )
    assert last["adaptiveserve_ttfb_seconds_sum{}"] == pytest.approx(sum(ttft for _, ttft in truth))


def test_the_route_samples_are_copied_and_a_missing_answer_is_not_zero(replay) -> None:
    found = series(replay[1])
    first = BEGIN + 1
    assert found['adaptiveserve_worker_up{worker="replica-a"}'][0] == (first, 1)
    assert found['adaptiveserve_worker_up{worker="replica-b"}'][0] == (first, 0)
    assert found['adaptiveserve_worker_reserved_tokens{worker="replica-a",kind="prefill"}'][0] == (first, 640)
    assert found['vllm:num_requests_waiting{worker="replica-a"}'][0] == (first, 1)
    assert 'vllm:num_requests_waiting{worker="replica-b"}' not in found


def test_each_policy_is_shown_only_while_its_gateway_ran(replay) -> None:
    found = series(replay[1])
    for i, policy in enumerate(("round-robin", "cost-aware")):
        times = [t for t, _ in found[f'adaptiveserve_info{{policy="{policy} (REPLAY)",max_in_flight="none"}}']]
        assert (times[0], times[-1]) == (BEGIN + i * 60 + 1, BEGIN + i * 60 + 50)


def test_the_file_is_openmetrics_with_each_family_once(replay) -> None:
    lines = replay[1]
    families = [line.split()[2] for line in lines if line.startswith("# TYPE")]
    assert len(families) == len(set(families))
    assert lines[-1] == "# EOF"
    assert all(s == sorted(s) for s in series(lines).values())


@pytest.mark.parametrize("factor", [0.3, 6], ids=["too_few_open_requests", "longer_than_the_run"])
def test_a_run_that_does_not_fit_the_gateway_is_refused(tmp_path: Path, factor: float) -> None:
    write_run(tmp_path)
    path = tmp_path / "results" / f"{RUNS[1]}.json"
    result = json.loads(path.read_text())
    result["latencies"] = [factor * latency for latency in result["latencies"]]
    path.write_text(json.dumps(result))
    with pytest.raises(SystemExit, match=f"{RUNS[1]}: refused"):
        list(openmetrics(tmp_path))
