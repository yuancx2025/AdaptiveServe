"""Replays a benchmark run as if Prometheus had recorded it: `make observe-replay`.

    uv run python -m benchmarks.replay_metrics experiments/raw/w4-main-principal --out metrics.om

The output is a REPLAY, not a recording: an OpenMetrics file rebuilt from the
run's evidence, for `promtool tsdb create-blocks-from openmetrics`.

  * route-samples.csv has what the gateway and vLLM said about each replica once
    a second. Those numbers are copied. Each tick is one scrape, so a second in
    which the gateway was down has no sample.
  * results/*.json has the times of every request, measured by the client and not
    by the gateway, on a clock (perf_counter) that started at an unknown moment.
    The moment is fitted: the client's own count of open requests has to match
    the gateway's. A run where no moment fits is refused.

Warm-up requests are left out, because their times were not saved. The replica
that served a request was not saved either, so the histogram has no worker label.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path

from gateway.metrics import TTFB_BUCKETS

CLOCK_STEP = 0.05  # seconds between the clocks that are tried
Samples = Iterable[tuple[float, float]]  # (unix time, value)


@dataclass(frozen=True)
class Run:
    policy: str
    gateway_start: float
    end: float
    requests: list[tuple[float, float]]  # (unix time of the last token, seconds to the first)


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def fit_clock(
    starts: list[float], ends: list[float], in_flight: list[tuple[float, int]], first: float, last: float
) -> tuple[float, float, float]:
    """Finds what to add to the client's times to get unix times. Every request
    lies between `first` and `last`. Returns it with its error (RMS, in requests)
    and the lowest error of the clocks that are a second or more away from it."""
    starts, ends = sorted(starts), sorted(ends)

    def error(offset: float) -> float:
        off = (bisect_right(starts, t - offset) - bisect_right(ends, t - offset) - n for t, n in in_flight)
        return math.sqrt(sum(x * x for x in off) / max(1, len(in_flight)))

    low, high = first - starts[0], last - ends[-1]
    tried = [(error(o), o) for o in (low + i * CLOCK_STEP for i in range(int((high - low) / CLOCK_STEP) + 1))]
    best, offset = min(tried, default=(math.inf, low))
    return offset, best, min((e for e, o in tried if abs(o - offset) >= 1), default=0.0)


def read_runs(path: Path, ticks: dict[float, list[dict[str, str]]]) -> Iterator[Run]:
    events = read_csv(path / "events.csv")
    at = {(e["event"], e["detail"]): float(e["unix_time"]) for e in events}
    in_flight = [(t, sum(int(r["gw_in_flight"]) for r in rows)) for t, rows in ticks.items()]
    for name in (e["detail"] for e in events if e["event"] == "run_start"):
        result = json.loads((path / "results" / f"{name}.json").read_text())
        if "start_times" not in result:
            sys.exit(f"{name}: no start time per request, so nothing to replay (Week 4 was the first to save them)")
        if result["failed"]:
            sys.exit(f"{name}: {result['failed']} requests failed, and the client does not know their outcome")
        starts = result["start_times"]
        ends = [s + latency for s, latency in zip(starts, result["latencies"], strict=True)]
        first, last = at["run_start", name], at["run_end", name]
        window = [(t, n) for t, n in in_flight if first <= t <= last]
        offset, error, elsewhere = fit_clock(starts, ends, window, first, last)
        begin, finish = (time.strftime("%H:%M:%S", time.localtime(t + offset)) for t in (min(starts), max(ends)))
        print(f"REPLAY {name:32} {begin} to {finish}  {len(starts)} requests, open requests off by {error:.2f} (RMS)")
        if error * 2 >= elsewhere:
            sys.exit(f"{name}: refused, no clear fit (the best clock 1 s or more away is off by {elsewhere:.2f})")
        requests = sorted((end + offset, ttft) for end, ttft in zip(ends, result["ttfts"], strict=True))
        # Run names are WORKLOAD_POLICY_rateR_rN (week4-cost.sbatch).
        yield Run(name.split("_")[1], at["gateway_start", name], last, requests)


def openmetrics(path: Path) -> Iterator[str]:
    ticks: dict[float, list[dict[str, str]]] = {}
    for row in read_csv(path / "route-samples.csv"):
        ticks.setdefault(float(row["unix_time"]), []).append(row)
    runs = list(read_runs(path, ticks))
    requests = [r for run in runs for r in run.requests]
    workers = sorted({row["worker"] for rows in ticks.values() for row in rows})

    def series(name: str, labels: str, samples: Samples) -> Iterator[str]:
        return (f"{name}{{{labels}}} {float(value)} {t:.3f}" for t, value in samples)

    def per_worker(name: str, column: str, labels: str = "") -> Iterator[str]:
        for worker in workers:
            cells = ((t, row[column]) for t, rows in ticks.items() for row in rows if row["worker"] == worker)
            # An empty cell is a replica that did not answer: no sample, and not 0.
            samples = ((t, cell == "up" if column == "health" else float(cell)) for t, cell in cells if cell)
            yield from series(name, f'worker="{worker}"{labels}', samples)

    for name, source in (
        ("adaptiveserve_worker_in_flight", "gw_in_flight"),
        ("adaptiveserve_worker_up", "health"),
        ("vllm:num_requests_running", "running"),
        ("vllm:num_requests_waiting", "waiting"),
    ):
        yield f"# TYPE {name} gauge"
        yield from per_worker(name, source)
    yield "# TYPE adaptiveserve_worker_reserved_tokens gauge"
    for kind in ("prefill", "decode"):
        yield from per_worker("adaptiveserve_worker_reserved_tokens", f"reserved_{kind}_tokens", f',kind="{kind}"')

    yield "# TYPE adaptiveserve_info gauge"
    for policy in dict.fromkeys(run.policy for run in runs):
        served = [(run.gateway_start, run.end) for run in runs if run.policy == policy]
        up = ((t, 1) for t in ticks if any(start <= t <= end for start, end in served))
        # On the page itself, so that a screenshot says what it is.
        yield from series("adaptiveserve_info", f'policy="{policy} (REPLAY)",max_in_flight="none"', up)

    # The runs share one set of counters. In the job each run had its own gateway,
    # and its counters began at 0; rate() reads both the same way.
    ends = [end for end, _ in requests]
    # The end of a run is a sample too: its last tick can come before its last request ends.
    sampled = sorted({*ticks, *(run.end for run in runs)})

    def finished(times: list[float]) -> Samples:
        return ((t, bisect_right(times, t)) for t in sampled)

    yield "# TYPE adaptiveserve_requests counter"
    yield from series("adaptiveserve_requests_total", 'endpoint="completions",outcome="ok"', finished(ends))
    yield "# TYPE adaptiveserve_ttfb_seconds histogram"
    for bound in (*TTFB_BUCKETS, math.inf):
        le = "+Inf" if bound == math.inf else bound
        in_bucket = [end for end, ttft in requests if ttft <= bound]
        yield from series("adaptiveserve_ttfb_seconds_bucket", f'le="{le}"', finished(in_bucket))
    totals = [0.0, *accumulate(ttft for _, ttft in requests)]
    yield from series("adaptiveserve_ttfb_seconds_sum", "", ((t, totals[n]) for t, n in finished(ends)))
    yield from series("adaptiveserve_ttfb_seconds_count", "", finished(ends))
    yield "# EOF"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("run", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    args.out.write_text("\n".join(openmetrics(args.run)) + "\n")
    print(f"REPLAY, not a recording: client-measured times on a fitted clock, in {args.out}")


if __name__ == "__main__":
    main()
