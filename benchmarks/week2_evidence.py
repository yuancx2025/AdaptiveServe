"""Regenerate the seven Week 2 report summaries from the sanitized runs.

python benchmarks/week2_evidence.py experiments/raw

During collection, --raw-drills PATH exports a small allowlist of events
from the private drill gateway logs. Later runs read that CSV directly.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
from datetime import datetime
from pathlib import Path

WORKLOAD_FIELDS = (
    "cell",
    "worker",
    "samples",
    "peak_running",
    "p95_waiting",
    "peak_waiting",
    "median_abs_gateway_vs_engine",
    "peak_kv_fraction",
)
DRILL_FIELDS = ("drill", "time", "msg", "worker", "status", "outcome", "truncated", "from", "to", "bytes")


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def write_csv(path: Path, fields: tuple[str, ...], rows: list[tuple]) -> None:
    with path.open("w", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(fields)
        writer.writerows(rows)


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n")


def quantile(values: list[int], fraction: float) -> int:
    """Nearest-rank quantile, with the lower middle value for even medians."""
    return sorted(values)[math.ceil(fraction * len(values)) - 1]


def windows(events: list[dict[str, str]], pattern: str):
    ends = {row["detail"]: float(row["unix_time"]) for row in events if row["event"] == "run_end"}
    for row in events:
        cell = row["detail"]
        if row["event"] == "run_start" and re.fullmatch(pattern, cell):
            yield cell, float(row["unix_time"]), ends[cell]


def workload_rows(run: Path, pattern: str) -> list[tuple]:
    samples = read_csv(run / "route-samples.csv")
    rows = []
    for cell, start, end in windows(read_csv(run / "events.csv"), pattern):
        by_worker: dict[str, list[dict[str, str]]] = {}
        for sample in samples:
            if start <= float(sample["unix_time"]) <= end and sample["running"] and sample["waiting"]:
                by_worker.setdefault(sample["worker"], []).append(sample)
        for worker, records in sorted(by_worker.items()):
            running = [int(row["running"]) for row in records]
            waiting = [int(row["waiting"]) for row in records]
            differences = [
                abs(int(row["gw_in_flight"]) - active - queued)
                for row, active, queued in zip(records, running, waiting, strict=True)
            ]
            # Use the shortest float representation so telemetry retains its precision.
            kv = max(float(row["kv_usage"] or 0) for row in records)
            rows.append(
                (
                    cell,
                    worker,
                    len(records),
                    max(running),
                    quantile(waiting, 0.95),
                    max(waiting),
                    quantile(differences, 0.5),
                    str(kv) if kv else "0",
                )
            )
    return rows


def cpu_rows(run: Path) -> list[tuple]:
    rows = []
    for cell, start, end in windows(read_csv(run / "events.csv"), r"B_c64_r[123]"):
        round_number = cell.rsplit("_", 1)[1]
        values = [
            int(row["cpu_percent"])
            for row in read_csv(run / f"gateway-cpu-B_{round_number}.csv")
            if start <= float(row["unix_time"]) <= end
        ]
        rows.append((cell, len(values), quantile(values, 0.5), quantile(values, 0.95), max(values)))
    return rows


def capture_events(raw: Path, output: Path) -> None:
    """Project known gateway events without IDs, bodies, errors or URLs."""
    rows = []
    for drill in ("cancel", "kill"):
        for line in (raw / f"gateway-drill_{drill}.log").read_text().splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("msg") in ("worker health changed", "request finished"):
                rows.append((drill, *(record.get(field) for field in DRILL_FIELDS[1:])))
    write_csv(output, DRILL_FIELDS, rows)


def abort_count(run: Path, phase: str, worker: str) -> int:
    suffix = worker.rsplit("-", 1)[1]
    metrics = (run / f"vllm-metrics-drill_cancel-{phase}-{suffix}.txt").read_text().splitlines()
    return int(
        sum(
            float(line.rsplit(maxsplit=1)[1])
            for line in metrics
            if line.startswith("vllm:request_success_total{") and 'finished_reason="abort"' in line
        )
    )


def build_drill_summaries(run: Path) -> None:
    events = read_csv(run / "events.csv")
    gateway = read_csv(run / "drill-gateway-events.csv")
    routes = read_csv(run / "routing-check.csv")

    gone = next(row for row in events if row["event"] == "client_gone")
    worker = gone["detail"]
    gone_at = float(gone["unix_time"])
    cancelled = next(row for row in gateway if row["drill"] == "cancel" and row["outcome"] == "client_cancelled")
    gauge_rows = []
    for sample in read_csv(run / "route-samples.csv"):
        relative = float(sample["unix_time"]) - gone_at
        if sample["worker"] == worker and abs(relative) <= 4:
            gauge_rows.append(
                (round(relative, 3), worker, sample["gw_in_flight"], sample["running"], sample["waiting"])
            )
    abort_log = next(row["detail"] for row in events if row["event"] == "vllm_aborted_lines")
    abort_lines = dict(pair.split("=", 1) for pair in abort_log.split())
    write_csv(
        run / "cancellation-gauges.csv",
        ("seconds_from_client_gone", "worker", "gateway_in_flight", "engine_running", "engine_waiting"),
        gauge_rows,
    )
    write_json(
        run / "cancellation.json",
        {
            "worker": worker,
            "gateway_outcome": cancelled["outcome"],
            "gateway_status": int(cancelled["status"]),
            "truncated": cancelled["truncated"] == "True",
            "bytes_relayed": int(cancelled["bytes"]),
            "vllm_abort_counter_before": abort_count(run, "before", worker),
            "vllm_abort_counter_after": abort_count(run, "after", worker),
            "vllm_abort_log_lines": int(abort_lines[worker]),
        },
    )

    failed = "replica-b"
    survivor = "replica-a"
    kill = next(row for row in events if row["event"] == "replica_kill" and row["detail"] == failed)
    killed_at = float(kill["unix_time"])
    markers = {
        (row["event"], row["detail"]): float(row["unix_time"]) for row in events if float(row["unix_time"]) >= killed_at
    }
    kill_rows = [row for row in gateway if row["drill"] == "kill"]

    def event_time(row: dict[str, str]) -> float:
        return datetime.fromisoformat(row["time"]).timestamp()

    down = next(event_time(r) for r in kill_rows if r["worker"] == failed and r["to"] == "down")
    up = next(event_time(r) for r in kill_rows if r["worker"] == failed and r["from"] == "down" and r["to"] == "up")
    timeline = [
        (killed_at, "replica_kill", failed),
        (markers["replica_gone", failed], "gpu_freed", failed),
        (down, "health_down", failed),
        (markers["run_end", "drill_kill"], "kill_load_ended", ""),
        (markers["replica_start", failed], "replica_restart", failed),
        (up, "health_up", failed),
        (markers["replica_healthy", failed], "direct_health_check_passed", failed),
    ]
    write_csv(
        run / "kill-timeline.csv",
        ("seconds_from_kill", "event", "worker"),
        [(0 if at == killed_at else f"{at - killed_at:.3f}", event, wid) for at, event, wid in timeline],
    )
    requests = [row for row in kill_rows if row["msg"] == "request finished"]
    during = [row for row in requests if down <= event_time(row) < up]
    post_kill = json.loads((run / "routes/drill_kill-after.json").read_text())
    write_json(
        run / "kill-outcomes.json",
        {
            "failed_connect_before_health_down": sum(
                row["worker"] == failed and row["status"] == "502" and killed_at <= event_time(row) < down
                for row in requests
            ),
            "truncated_on_failed_replica": sum(
                row["worker"] == failed and row["truncated"] == "True" for row in requests
            ),
            "survivor_ok_while_failed_replica_down": sum(
                row["worker"] == survivor and row["outcome"] == "ok" for row in during
            ),
            "failed_replica_responses_while_down": sum(row["worker"] == failed for row in during),
            "post_kill_in_flight": {row["id"]: row["in_flight"] for row in post_kill["workers"]},
            "least_request_busy_routes": [
                row["worker"] for row in routes if row["check"] == "bringup-least-request-busy"
            ],
            "recovery_routes": [row["worker"] for row in routes if row["check"] == "drill_recovery"],
        },
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="directory holding week2-replicas and week2-drills")
    parser.add_argument("--raw-drills", type=Path, help="private drill run directory, for the initial event export")
    args = parser.parse_args()

    replicas = args.root / "week2-replicas"
    drills = args.root / "week2-drills"
    if args.raw_drills:
        capture_events(args.raw_drills, drills / "drill-gateway-events.csv")
    for run, pattern in ((replicas, r"[ABC]_c(32|64)_r[123]"), (drills, r"H[12]_(rr|lr)_r[12]")):
        write_csv(run / "engine-workload.csv", WORKLOAD_FIELDS, workload_rows(run, pattern))
    write_csv(
        replicas / "gateway-cpu-summary.csv",
        ("cell", "samples", "median_pct_one_core", "p95_pct_one_core", "peak_pct_one_core"),
        cpu_rows(replicas),
    )
    build_drill_summaries(drills)


if __name__ == "__main__":
    main()
