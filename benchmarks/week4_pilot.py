"""Audit the single predeclared P5 pilot; no automatic confirmation."""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path

from benchmarks.week4_posthoc import percentile, route_delta
from benchmarks.week4_report import read_csv, read_json, write_csv

POLICIES = ("least-request", "affinity-only", "prefix-aware", "cost-aware")
RATE, MEASURED, SEED = 6, 400, 5101


def audit(run):
    results = []
    paired = None
    for label in POLICIES:
        cell = f"P5-{label}"
        rows = read_csv(run / "joined" / f"{cell}.csv")
        client = read_csv(run / "client" / f"{cell}.csv")
        assert len(rows) == len(client) and all(r["outcome"] == "ok" for r in rows)
        assert [int(r["ordinal"]) for r in rows] == list(range(len(rows)))
        measured = [r for r in rows if r["cohort"] == "measured"]
        assert len(measured) == MEASURED
        assert all(int(r["input_tokens"]) == 3264 and int(r["requested"]) == int(r["realized"]) for r in rows)
        offsets = [float(r["at_ms"]) for r in rows]
        actual = [float(r["actual_ms"]) for r in rows]
        identity = [(r["ordinal"], r["at_ms"], r["requested"], r["episode"], r["rank"]) for r in rows]
        if paired is None:
            paired = (identity, actual)
        assert identity == paired[0]
        assert max(abs(a - b) for a, b in zip(actual, offsets, strict=True)) <= 100
        assert max(abs(a - b) for a, b in zip(actual, paired[1], strict=True)) <= 100
        before, after = [read_json(run / "routes" / f"{cell}-{stage}.json") for stage in ("before", "after")]
        for snapshot in (before, after):
            assert all(
                w["health"] == "up"
                and w["in_flight"] == w["reserved_prefill_tokens"] == w["reserved_decode_tokens"] == 0
                for w in snapshot["workers"]
            )
        assert before["policy"] == after["policy"] == ("prefix-aware" if label == "affinity-only" else label)
        if label in ("affinity-only", "prefix-aware"):
            assert before["affinity"]["load_gap"] == (1_000_000 if label == "affinity-only" else 8)
            assert before["affinity"]["min_match_bytes"] == 1024
        if label == "cost-aware":
            assert before["cost"]["queue_weight"] == 0.1
        route_delta(before, after)
        gaps = []
        completed = 0
        for b, a in zip(before["workers"], after["workers"], strict=True):
            assert a["id"] == b["id"] and a["transitions"] == b["transitions"]
            assert sum(a["outcomes"].get(k, 0) - b["outcomes"].get(k, 0) for k in a["outcomes"] if k != "ok") == 0
            completed += a["outcomes"].get("ok", 0) - b["outcomes"].get("ok", 0)
            predicted_bytes = a["prefix"]["prompt_bytes"] - b["prefix"]["prompt_bytes"]
            query = a["engine_cache"]["query_tokens"] - b["engine_cache"]["query_tokens"]
            assert bool(predicted_bytes) == bool(query)
            if query:
                predicted = (a["prefix"]["matched_bytes"] - b["prefix"]["matched_bytes"]) / predicted_bytes
                counted = (a["engine_cache"]["hit_tokens"] - b["engine_cache"]["hit_tokens"]) / query
                gaps.append(abs(predicted - counted) * 100)
        assert completed == len(rows)
        assert gaps and max(gaps) <= 5
        cpu = max(float(r["cpu_percent"]) for r in read_csv(run / f"gateway-cpu-{cell}.csv"))
        assert cpu < 70
        routing = percentile([float(r["routing_duration_ms"]) for r in rows], 0.99)
        assert routing < 1
        # Common offered window: [60s, last scheduled arrival + 1/rate).
        end = offsets[-1] + 1000 / RATE
        span = (end - 60000) / 1000
        departures = sum(60000 <= float(r["actual_ms"]) + float(r["latency_ms"]) < end for r in rows)
        arrivals = sum(60000 <= float(r["actual_ms"]) < end for r in rows)
        anchor = float(client[0]["anchor_unix"])
        samples = [
            r for r in read_csv(run / "route-samples.csv") if anchor + 60 <= float(r["unix_time"]) < anchor + end / 1000
        ]
        grouped = {}
        for r in samples:
            assert r["health"] == "up"
            grouped.setdefault(r["unix_time"], []).append(r)
        ticks = [rs for _, rs in sorted(grouped.items()) if len(rs) == 2]
        assert len(ticks) >= 10
        active = [rs for rs in ticks if sum(float(r["gw_in_flight"]) for r in rs) > 0]
        assert active
        pressure = statistics.mean(
            any(float(r["running"]) >= 12 or float(r["waiting"]) > 0 for r in rs) for rs in active
        )
        waiting = [sum(float(r["waiting"]) for r in rs) for rs in active]
        quarter = max(1, len(waiting) // 4)
        backlog_growth = statistics.mean(waiting[-quarter:]) - statistics.mean(waiting[:quarter])
        quartiles = [sum(int(r["diversion"]) for r in measured[i * 100 : (i + 1) * 100]) for i in range(4)]
        good = sum(float(r["ttft_ms"]) <= 1000 and float(r["tpot_ms"]) <= 40 for r in measured)
        results.append(
            {
                "label": label,
                "measured": len(measured),
                "prelude": len(rows) - len(measured),
                "goodput": good / span,
                "slo_share": good / MEASURED,
                "p95_ttft_ms": percentile([float(r["ttft_ms"]) for r in measured], 0.95),
                "diversions": sum(quartiles),
                "diversion_quartiles": sum(v > 0 for v in quartiles),
                "departure_arrival_ratio": departures / arrivals,
                "pressure_share": pressure,
                "waiting_growth": backlog_growth,
                "max_cache_gap_pp": max(gaps),
                "peak_cpu": cpu,
                "routing_p99_ms": routing,
            }
        )
    # Coverage and reference stability only; never choose on relative goodput.
    ca = next(r for r in results if r["label"] == "cost-aware")
    ref = next(r for r in results if r["label"] == "prefix-aware")
    go = (
        ca["diversions"] >= 4
        and ca["diversion_quartiles"] >= 2
        and ref["departure_arrival_ratio"] >= 0.95
        and ref["pressure_share"] >= 0.10
        and ref["waiting_growth"] <= 2
    )
    write_csv(run / "pilot-summary.csv", results)
    gate = {
        "pilot_gate": "GO-PREREGISTER-CONFIRMATION" if go else "NO-GO",
        "candidate": "C1",
        "rate": RATE,
        "seed": SEED,
        "measured_per_policy": MEASURED,
        "confirmation_submitted": False,
        "rule": "coverage >=4, spread >=2 quartiles; gap8 departures/arrivals >=.95, pressure >=.1, waiting growth <=2",
    }
    (run / "pilot-gate.json").write_text(json.dumps(gate, indent=2) + "\n")
    print(gate)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("run", type=Path)
    audit(p.parse_args().run)
