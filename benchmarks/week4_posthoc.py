"""Independent secondary analysis of the accepted Week 4 matrix (no GPU).

Does not modify or import the frozen report's main generator.
python -m benchmarks.week4_posthoc --output docs/reports/week4-followup/posthoc
"""

from __future__ import annotations

import argparse
import json
import math
import statistics as st
from collections import defaultdict
from pathlib import Path

from benchmarks.week4_report import bars, expected, read_csv, read_json, write_csv

RAW = Path("experiments/raw")
RUNS = ("w4-main-principal", "w4-main-moderate", "w4-main-controls-retry")
CUTOFFS = (0, 15, 20, 30, 45, 60)
BANDS = ((64, 191), (192, 319), (320, 448))
TOL = 1e-6


def percentile(values, q):
    if not values:
        return None
    data = sorted(values)
    index = (len(data) - 1) * q
    low = math.floor(index)
    return data[low] + (data[min(low + 1, len(data) - 1)] - data[low]) * (index - low)


def detailed(result, expected_count=1600):
    fields = ("ttfts", "latencies", "output_lens", "input_lens", "start_times")
    arrays = [result[k] for k in fields]
    if result["completed"] != expected_count or result["failed"] != 0 or any(len(a) != expected_count for a in arrays):
        raise ValueError("incomplete or misaligned results")
    duration = result["duration"]
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("invalid duration")
    t, end, lengths, inputs, timestamps = arrays
    if any(not math.isfinite(v) for arr in arrays for v in arr):
        raise ValueError("nonfinite array")
    if timestamps != sorted(timestamps) or min(lengths) < 1 or min(inputs) < 1:
        raise ValueError("nonmonotonic send times or invalid token lengths")
    if any(x < 0 or y < x for x, y in zip(t, end, strict=True)):
        raise ValueError("invalid latency")
    return [
        {
            "send": ts - timestamps[0],
            "ttft": x * 1000,
            "tpot": (y - x) * 1000 / (n - 1) if n > 1 else 0.0,
            "latency": y,
            "output": n,
            "input": inp,
        }
        for x, y, n, inp, ts in zip(t, end, lengths, inputs, timestamps, strict=True)
    ]


def cohort(rows, cutoff, duration):
    selected = [r for r in rows if r["send"] >= cutoff]

    def good(r):
        return r["ttft"] <= 1000 and r["tpot"] <= 40

    miss = [r for r in rows if not good(r)]
    count = len(selected)
    span = max((r["send"] + r["latency"] for r in selected), default=0) - selected[0]["send"] if count else 0
    n_good = sum(good(r) for r in selected)
    return {
        "cutoff_s": cutoff,
        "cohort": count,
        **{
            f"p{q}_{metric}_ms": percentile([r[metric] for r in selected], q / 100)
            for metric in ("ttft", "tpot")
            for q in (50, 95, 99)
        },
        "good": n_good,
        "good_share": n_good / count if count else None,
        "goodput_selected_span": n_good / span if span > 0 else None,
        # Full reported benchmark duration is the original metric's denominator, not the span above.
        "goodput_per_original_duration": n_good / duration,
        "misses_full": len(miss),
        "misses_before": sum(r["send"] < cutoff for r in miss),
        "miss_share_before": sum(r["send"] < cutoff for r in miss) / len(miss) if miss else None,
    }


def route_delta(before, after):
    b, a = ({w["id"]: w for w in snap["workers"]} for snap in (before, after))
    if set(b) != set(a) or len(b) != 2:
        raise ValueError("workers mismatch")
    total = defaultdict(int)
    query, hit = 0, 0
    for wid in b:
        x, y = b[wid], a[wid]
        if x["health"] != "up" or y["health"] != "up" or x["transitions"] != y["transitions"]:
            raise ValueError("unhealthy worker")
        for reason in set(x["prefix"]["reasons"]) | set(y["prefix"]["reasons"]):
            delta = y["prefix"]["reasons"].get(reason, 0) - x["prefix"]["reasons"].get(reason, 0)
            if delta < 0:
                raise ValueError("counter reset")
            total[reason] += delta
        q = y["engine_cache"]["query_tokens"] - x["engine_cache"]["query_tokens"]
        h = y["engine_cache"]["hit_tokens"] - x["engine_cache"]["hit_tokens"]
        if not 0 <= h <= q:
            raise ValueError("invalid cache counters")
        query += q
        hit += h
    if query <= 0:
        raise ValueError("no cache evidence")
    return {
        "affinity": total["affinity"],
        "load": total["load"],
        "no_match": total["no_match"],
        "hit_pct": 100 * hit / query,
    }


def queue_window(samples, start, end):
    grouped = defaultdict(dict)
    keys = ("running", "waiting", "gw_in_flight", "reserved_prefill_tokens", "reserved_decode_tokens")
    for r in samples:
        t = float(r["unix_time"])
        if start <= t <= end:
            if r["worker"] in grouped[t]:
                raise ValueError("duplicate worker sample")
            grouped[t][r["worker"]] = [float(r[k]) for k in keys]
    if not grouped or any(len(g) != 2 for g in grouped.values()):
        raise ValueError("missing paired samples")
    active = [list(g.values()) for g in grouped.values() if sum(x[2] for x in g.values()) > 0]
    if not active:
        raise ValueError("no active samples")
    return {
        "samples": len(grouped),
        "active_samples": len(active),
        **{f"mean_total_{k}": st.mean(a[i] + b[i] for a, b in active) for i, k in enumerate(keys)},
        **{f"mean_abs_diff_{k}": st.mean(abs(a[i] - b[i]) for a, b in active) for i, k in enumerate(keys)},
    }


def calculate(output):
    output.mkdir(parents=True, exist_ok=True)
    cells, cutoffs, bands, pairs, queue = [], [], [], [], []
    seen, all_times = set(), defaultdict(list)
    for run_name in RUNS:
        run = RAW / run_name
        samples = read_csv(run / "route-samples.csv")
        events = defaultdict(dict)
        for e in read_csv(run / "events.csv"):
            if e["event"] in ("run_start", "run_end"):
                events[e["detail"]][e["event"]] = float(e["unix_time"])
        for row in read_csv(run / "summary.csv"):
            name = row["name"]
            if name in seen or name not in expected():
                raise ValueError(f"unexpected cell {name}")
            seen.add(name)
            w, rate, policy, round_ = expected()[name]
            ident = {"workload": w, "rate": rate, "policy": policy, "round": round_}
            d = read_json(run / "results" / f"{name}.json")
            requests = detailed(d)
            all_times[w, rate, round_].append(
                (policy, d["input_lens"], d["output_lens"], [r["send"] for r in requests])
            )
            metrics = cohort(requests, 0, d["duration"])
            for derived, key in (
                (metrics["p95_ttft_ms"], "p95_ttft_ms"),
                (metrics["goodput_per_original_duration"], "request_goodput"),
            ):
                if not math.isclose(derived, float(row[key]), rel_tol=TOL, abs_tol=TOL) or not math.isclose(
                    derived, float(d[key]), rel_tol=TOL, abs_tol=TOL
                ):
                    raise ValueError(f"{name}: {key} audit mismatch")
            reason = route_delta(*(read_json(run / "routes" / f"{name}-{s}.json") for s in ("before", "after")))
            cells.append(
                {
                    **ident,
                    "p95_ttft_ms": metrics["p95_ttft_ms"],
                    "goodput": metrics["goodput_per_original_duration"],
                    **reason,
                    "strict_diversion_share": reason["load"] / 1600
                    if policy in ("cost-aware", "prefix-aware")
                    else None,
                }
            )
            for cutoff in CUTOFFS:
                cutoffs.append({**ident, **cohort(requests, cutoff, d["duration"])})
            if w == "P4":
                for lo, hi in BANDS:
                    values = [r["ttft"] for r in requests if lo <= r["output"] <= hi]
                    bands.append(
                        {
                            **ident,
                            "band": f"{lo}-{hi}",
                            "requests": len(values),
                            "p95_ttft_ms": percentile(values, 0.95),
                        }
                    )
            ev = events[name]
            queue.append({**ident, **queue_window(samples, ev["run_start"], ev["run_end"])})
    if seen != set(expected()):
        raise ValueError("missing cells")
    max_send, max_reference_send = 0.0, 0.0
    for group in all_times.values():
        for idx, (_policy, inp, out, times) in enumerate(group):
            for _, inp2, out2, times2 in group[idx + 1 :]:
                if inp != inp2 or out != out2:
                    raise ValueError("paired length mismatch")
                delta = max(abs(x - y) * 1000 for x, y in zip(times, times2, strict=True))
                max_send = max(max_send, delta)
                if idx == 0:
                    max_reference_send = max(max_reference_send, delta)
    groups = defaultdict(dict)
    for r in cells:
        groups[r["workload"], r["rate"], r["round"]][r["policy"]] = r
    for (w, rate, round_), g in sorted(groups.items()):
        ca = g["cost-aware"]
        for ref in ("prefix-aware", "least-request"):
            b = g[ref]
            pairs.append(
                {
                    "workload": w,
                    "rate": rate,
                    "round": round_,
                    "reference": ref,
                    "p95_relative_pct": 100 * (ca["p95_ttft_ms"] / b["p95_ttft_ms"] - 1),
                    "p95_ca": ca["p95_ttft_ms"],
                    "p95_ref": b["p95_ttft_ms"],
                    "goodput_diff": ca["goodput"] - b["goodput"],
                    "hit_pp": ca["hit_pct"] - b["hit_pct"],
                }
            )
    agg = []
    for condition in sorted({(r["workload"], r["rate"], r["reference"]) for r in pairs}):
        rs = [r for r in pairs if (r["workload"], r["rate"], r["reference"]) == condition]
        agg.append(
            {
                "workload": condition[0],
                "rate": condition[1],
                "reference": condition[2],
                "rounds": len(rs),
                "ratio_of_means_pct": 100 * (st.mean(r["p95_ca"] for r in rs) / st.mean(r["p95_ref"] for r in rs) - 1),
                "mean_paired_pct": st.mean(r["p95_relative_pct"] for r in rs),
                "paired_p95_sd_pct": st.stdev(r["p95_relative_pct"] for r in rs) if len(rs) > 1 else None,
                "mean_goodput_diff": st.mean(r["goodput_diff"] for r in rs),
                "paired_goodput_sd": st.stdev(r["goodput_diff"] for r in rs) if len(rs) > 1 else None,
                "p95_wins": sum(r["p95_relative_pct"] < 0 for r in rs),
                "goodput_wins": sum(r["goodput_diff"] > 0 for r in rs),
            }
        )

    def aggregate(rows, keys):
        out = []
        for group in sorted({tuple(r[k] for k in keys) for r in rows}):
            rs = [r for r in rows if tuple(r[k] for k in keys) == group]
            out.append(
                {
                    **dict(zip(keys, group, strict=True)),
                    "rounds": len(rs),
                    **{
                        k: st.mean(vals) if (vals := [r[k] for r in rs if r[k] is not None]) else None
                        for k in rs[0]
                        if k not in keys and k != "round" and isinstance(rs[0][k], (int, float, type(None)))
                    },
                }
            )
        return out

    ca = aggregate(cutoffs, ("workload", "rate", "policy", "cutoff_s"))
    qa = aggregate(queue, ("workload", "rate", "policy"))
    ba = aggregate(bands, ("workload", "rate", "policy", "band"))
    for filename, data in (
        ("cells", cells),
        ("cutoffs", cutoffs),
        ("cutoff-aggregate", ca),
        ("paired-rounds", pairs),
        ("paired-aggregate", agg),
        ("queue-rounds", queue),
        ("queue-aggregate", qa),
        ("p4-bands", bands),
        ("p4-band-aggregate", ba),
    ):
        write_csv(output / f"{filename}.csv", data)
    for w, rate in (("P1", 13), ("P2", 13), ("P3", 13)):
        bars(
            output / f"{w}-cutoffs.svg",
            f"{w} @ {rate}/s: post-hoc mean per-round p95 TTFT (ms)",
            [
                (
                    f">={c}s",
                    {
                        r["policy"]: r["p95_ttft_ms"]
                        for r in ca
                        if r["workload"] == w
                        and r["rate"] == rate
                        and r["cutoff_s"] == c
                        and r["p95_ttft_ms"] is not None
                    },
                )
                for c in CUTOFFS
            ],
        )
    bars(
        output / "p4-queue-imbalance.svg",
        "P4: mean active-sample absolute queue imbalance (requests)",
        [
            (
                f"round {n}",
                {r["policy"]: r["mean_abs_diff_waiting"] for r in queue if r["workload"] == "P4" and r["round"] == n},
            )
            for n in (1, 2, 3)
        ],
    )
    bars(
        output / "p4-ttft-bands.svg",
        "P4: mean per-round p95 TTFT (ms), by generated output length",
        [(f"{lo}-{hi}", {r["policy"]: r["p95_ttft_ms"] for r in ba if r["band"] == f"{lo}-{hi}"}) for lo, hi in BANDS],
    )
    audit = {
        "cells": len(cells),
        "requests": len(cells) * 1600,
        "p95_goodput_match": True,
        "max_reference_send_delta_ms": max_reference_send,
        "max_all_pair_send_delta_ms": max_send,
        "tolerance": TOL,
        "post_hoc": True,
    }
    (output / "audit.json").write_text(json.dumps(audit, indent=2) + "\n")
    print(audit)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    calculate(args.output)


if __name__ == "__main__":
    main()
