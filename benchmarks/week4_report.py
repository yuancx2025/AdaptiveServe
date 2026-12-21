"""Audit the frozen Week 4 GPU-5 matrix and render only measured results.

Run on sanitized run directories, not the private server logs. No GPU required.
An incomplete or failed audit produces a draft and exits nonzero.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path

POLICIES = ("round-robin", "least-request", "prefix-aware", "cost-aware")
CONDITIONS = (("P2", 13, 3), ("P3", 13, 3), ("P2", 8, 1), ("P1", 13, 3), ("P4", 5, 3))
COLORS = ("#8b95a5", "#e09f3e", "#3479a9", "#208265")


def read_csv(path):
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def read_json(path):
    return json.loads(path.read_text())


def number(row, key):
    value = float(row[key])
    if not math.isfinite(value):
        raise ValueError(f"{key} is not finite")
    return value


def cell_name(w, policy, rate, round_):
    return f"{w}_{policy}_rate{rate}_r{round_}"


def expected():
    return {
        cell_name(w, p, r, n): (w, r, p, n)
        for w, r, rounds in CONDITIONS
        for p in POLICIES
        for n in range(1, rounds + 1)
    }


def write_csv(path, rows):
    if not rows:
        return
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def svg_text(x, y, label, size=13, anchor="start"):
    return f'<text x="{x}" y="{y}" font-size="{size}" text-anchor="{anchor}">{html.escape(str(label))}</text>'


def svg_save(path, title, body, width=1000, height=450):
    path.write_text(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="Arial,sans-serif" fill="#26364a">'
        f'<rect width="100%" height="100%" fill="white"/>{svg_text(32, 34, title, 19)}'
        + "".join(body)
        + "</svg>\n"
    )


def bars(path, title, groups):
    """Groups: (display label, policy -> measured statistic); omit missing bars."""
    if not groups:
        return
    ymax = max(v for _, values in groups for v in values.values()) or 1
    body = []
    x0, y0, h, area = 86, 352, 270, 880
    for i in range(6):
        y = y0 - h * i / 5
        body += [
            f'<line x1="{x0}" x2="966" y1="{y}" y2="{y}" stroke="#dce4eb"/>',
            svg_text(x0 - 8, y + 4, f"{ymax * i / 5:.3g}", anchor="end"),
        ]
    gwidth = area / len(groups)
    width = min(30, gwidth / 5)
    for j, (label, values) in enumerate(groups):
        cx = x0 + (j + 0.5) * gwidth
        for i, p in enumerate(POLICIES):
            if p not in values:
                continue
            value = values[p]
            x = cx + (i - 2) * width
            bh = value / ymax * h
            body += [
                f'<rect x="{x}" y="{y0 - bh}" width="{width - 2}" height="{bh}" fill="{COLORS[i]}">'
                f'<title>{html.escape(p)}: {value:.3f}</title></rect>'
            ]
        body.append(svg_text(cx, y0 + 20, label, 12, "middle"))
    for i, p in enumerate(POLICIES):
        x = 100 + 225 * i
        body += [f'<rect x="{x}" y="407" width="16" height="12" fill="{COLORS[i]}"/>', svg_text(x + 22, 418, p)]
    svg_save(path, title, body)


def trace(path, run, name):
    events = {e["event"]: float(e["unix_time"]) for e in read_csv(run / "events.csv") if e["detail"] == name}
    start, end = events["run_start"], events["run_end"]
    samples = defaultdict(lambda: defaultdict(float))
    keys = ("reserved_prefill_tokens", "reserved_decode_tokens", "running", "waiting")
    for row in read_csv(run / "route-samples.csv"):
        t = float(row["unix_time"])
        if start <= t <= end:
            for k in keys:
                samples[t][k] += float(row[k])
    if len(samples) < 2:
        raise ValueError("insufficient P3 route samples")
    body = []
    for panel, ks in enumerate((keys[:2], keys[2:])):
        y0 = 205 + panel * 190
        ymax = max(samples[t][k] for t in samples for k in ks) or 1
        for i in range(3):
            y = y0 - 130 * i / 2
            body += [
                f'<line x1="100" x2="970" y1="{y}" y2="{y}" stroke="#dce4eb"/>',
                svg_text(92, y + 4, f"{ymax * i / 2:.3g}", anchor="end"),
            ]
        for j, k in enumerate(ks):
            pts = " ".join(
                f"{100 + 870 * (t - start) / (end - start):.2f},{y0 - 130 * samples[t][k] / ymax:.2f}"
                for t in sorted(samples)
            )
            color = COLORS[j + 2]
            body += [
                f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="2"/>',
                svg_text(100 + j * 300, y0 + 17, k.replace("_", " ")),
            ]
    body.append(
        svg_text(
            535,
            437,
            f"Seconds from benchmark start: 0 – {end - start:.1f}; summed across both replicas",
            anchor="middle",
        )
    )
    svg_save(path, "P3 cost-aware, high rate, round 1 — reserved tokens vs engine counts", body)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("runs", nargs="+", type=Path)
    ap.add_argument("--output", required=True, type=Path)
    ap.add_argument("--predictions-dir", required=True, type=Path)
    ap.add_argument("--job-status", required=True, type=Path, help="sacct -X -n -P -o State,ExitCode")
    ap.add_argument("--commit", required=True, help="Exact preregistered checkout SHA")
    args = ap.parse_args()
    out = args.output
    out.mkdir(parents=True, exist_ok=True)
    exp = expected()
    errors, warnings, rows, observed, paired = [], [], [], set(), {}
    trace_source = None
    p4 = defaultdict(list)
    peak_cpu = peak_gap = max_send_delta = 0.0
    completed = 0

    def require(condition, msg):
        if not condition:
            errors.append(msg)

    states = [line.strip().split("|")[:2] for line in args.job_status.read_text().splitlines() if line.strip()]
    require(len(states) == 3 and all(s == ["COMPLETED", "0:0"] for s in states), f"GPU allocation states: {states}")

    for run in args.runs:
        try:
            m = read_json(run / "manifest.json")
            require(m["git"]["commit"] == args.commit and not m["git"]["dirty"], f"{run.name}: checkout mismatch")
            params = m["params"]
            for k, value in {
                "alpha": 0.1,
                "beta_p": 0.07256,
                "beta_d": 1.27,
                "ttft_slo_ms": 1000,
                "tpot_slo_ms": 40,
                "seed": 1,
                "requests": 1600,
                "load_gap": 8,
                "burstiness": 1,
            }.items():
                require(number(params, k) == value, f"{run.name}: {k} differs")
            require(set(params["policies"].split()) == set(POLICIES), f"{run.name}: wrong policies")
            require(
                len(m["gpus"]) == 2 and all("RTX PRO 6000" in g["name"] for g in m["gpus"]), f"{run.name}: GPU mismatch"
            )
            placement = read_csv(run / "placement.csv")
            require(len({r["gpu_uuid"] for r in placement}) == 2, f"{run.name}: placement")
            kv = read_csv(run / "kv-capacity.csv")
            require(len(kv) == 2 and all(int(r["kv_cache_tokens"]) == 192000 for r in kv), f"{run.name}: KV capacity")
            expected_names = {r["name"] for r in read_csv(run / "expected-results.csv")}
            summary = read_csv(run / "summary.csv")
            require({r["name"] for r in summary} == expected_names, f"{run.name}: planned vs summary mismatch")
            events = read_csv(run / "events.csv")
            event_pairs = {(e["event"], e["detail"]) for e in events}
        except (OSError, KeyError, ValueError) as exc:
            errors.append(f"{run.name}: missing/invalid metadata: {type(exc).__name__}")
            continue
        for row in summary:
            name = row["name"]
            if name not in exp or name in observed:
                errors.append(f"unexpected/duplicate cell: {name}")
                continue
            observed.add(name)
            w, rate, policy, round_ = exp[name]
            try:
                result = read_json(run / "results" / f"{name}.json")
                require(number(result, "completed") == 1600 and number(result, "failed") == 0, f"{name}: incomplete")
                completed += int(result["completed"])
                require(
                    number(result, "request_rate") == rate
                    and number(result, "burstiness") == 1
                    and result["max_concurrency"] is None,
                    f"{name}: open-loop flags",
                )
                require(
                    ("run_start", name) in event_pairs and ("run_end", name) in event_pairs,
                    f"{name}: missing timing evidence",
                )
                b, a = [read_json(run / "routes" / f"{name}-{stage}.json") for stage in ("before", "after")]
                before, after = [{x["id"]: x for x in d["workers"]} for d in (b, a)]
                require(
                    b["policy"] == a["policy"] == policy and set(before) == set(after) == {"replica-a", "replica-b"},
                    f"{name}: policy or workers",
                )
                route_count = 0
                query_tokens = hit_tokens = 0.0
                for wid in before:
                    x, y = before[wid], after[wid]
                    require(
                        x["health"] == y["health"] == "up" and x["transitions"] == y["transitions"],
                        f"{name}: {wid} health",
                    )
                    require(
                        all(
                            k["in_flight"] == k["reserved_prefill_tokens"] == k["reserved_decode_tokens"] == 0
                            for k in (x, y)
                        ),
                        f"{name}: {wid} ledger",
                    )
                    outcomes = {
                        k: y["outcomes"].get(k, 0) - x["outcomes"].get(k, 0)
                        for k in set(x["outcomes"]) | set(y["outcomes"])
                    }
                    require(all(v == 0 for k, v in outcomes.items() if k != "ok"), f"{name}: {wid} non-ok outcomes")
                    route_count += outcomes.get("ok", 0)
                    query_tokens += y["engine_cache"]["query_tokens"] - x["engine_cache"]["query_tokens"]
                    hit_tokens += y["engine_cache"]["hit_tokens"] - x["engine_cache"]["hit_tokens"]
                    pred, counted = row.get(f"predicted_hit_{wid}"), row.get(f"counted_hit_{wid}")
                    if pred not in (None, "") or counted not in (None, ""):
                        gap = abs(float(pred) - float(counted)) * 100
                        peak_gap = max(peak_gap, gap)
                        require(gap <= 5.000001, f"{name}: {wid} cache gap {gap:.2f}pp")
                    else:
                        require(outcomes.get("ok", 0) == 0, f"{name}: missing cache evidence for {wid}")
                require(route_count == 1600, f"{name}: routed count {route_count}")
                require(query_tokens > 0, f"{name}: missing engine tokens")
                cpu = number(row, "gateway_cpu_peak_percent")
                peak_cpu = max(peak_cpu, cpu)
                require(cpu < 70, f"{name}: gateway CPU {cpu}%")
                inputs, outputs, times = (result[k] for k in ("input_lens", "output_lens", "start_times"))
                require(len(inputs) == len(outputs) == len(times) == 1600, f"{name}: detailed records")
                rel = [t - times[0] for t in times]
                key = (w, rate, round_)
                if key in paired:
                    pi, po, pt = paired[key]
                    require(inputs == pi and outputs == po, f"{name}: mismatched paired length sequences")
                    if len(rel) == len(pt):
                        delta = max(abs(x - y) * 1000 for x, y in zip(rel, pt, strict=True))
                        max_send_delta = max(max_send_delta, delta)
                        if delta > 100:
                            warnings.append(f"{name}: actual send-time deviation {delta:.1f} ms")
                else:
                    paired[key] = inputs, outputs, rel
                if w == "P4":
                    for length, latency in zip(outputs, result["latencies"], strict=True):
                        band = min(3, max(0, (length - 64) // 96))
                        p4[band, policy].append(latency * 1000)
                if name == "P3_cost-aware_rate13_r1":
                    trace_source = run, name
                cells = {
                    "workload": w,
                    "rate": rate,
                    "policy": policy,
                    "round": round_,
                    "hit_pct": 100 * hit_tokens / query_tokens,
                    "achieved_rate": number(row, "achieved_rate"),
                    "achieved_over_offered": number(row, "achieved_over_offered"),
                    "client_span_over_offer_window": number(row, "client_span_over_offer_window"),
                    "p50_ttft_ms": number(row, "median_ttft_ms"),
                    "p95_ttft_ms": number(row, "p95_ttft_ms"),
                    "p95_tpot_ms": number(row, "p95_tpot_ms"),
                    "goodput": number(row, "request_goodput"),
                    "good_pct": 100 * number(row, "goodput_share"),
                    "cpu_peak_pct": cpu,
                    "completed": int(result["completed"]),
                    "failed": int(result["failed"]),
                }
                rows.append(cells)
            except (OSError, KeyError, ValueError, TypeError, ZeroDivisionError, IndexError) as exc:
                errors.append(f"{name}: missing/invalid cell evidence: {type(exc).__name__}: {exc}")

    require(observed == set(exp), f"missing {len(set(exp) - observed)} cells: {', '.join(sorted(set(exp) - observed))}")
    require(len(rows) == 52 and completed == 83200, f"validated {len(rows)} cells, {completed} completed")
    if trace_source:
        try:
            trace(out / "p3-reserved-work.svg", *trace_source)
        except (OSError, KeyError, ValueError) as exc:
            errors.append(f"P3 trace unavailable: {exc}")
    else:
        errors.append("P3 trace unavailable")
    rows.sort(key=lambda x: (x["workload"], x["rate"], x["policy"], x["round"]))
    write_csv(out / "main-summary.csv", rows)
    aggregates = []
    for w, rate, _rounds in CONDITIONS:
        for policy in POLICIES:
            group = [r for r in rows if (r["workload"], r["rate"], r["policy"]) == (w, rate, policy)]
            if group:
                aggregates.append(
                    {
                        "workload": w,
                        "rate": rate,
                        "policy": policy,
                        "rounds": len(group),
                        **{
                            k: statistics.mean(r[k] for r in group)
                            for k in (
                                "hit_pct",
                                "achieved_rate",
                                "achieved_over_offered",
                                "client_span_over_offer_window",
                                "p50_ttft_ms",
                                "p95_ttft_ms",
                                "p95_tpot_ms",
                                "goodput",
                                "good_pct",
                                "cpu_peak_pct",
                            )
                        },
                    }
                )
    write_csv(out / "aggregate.csv", aggregates)
    for key, title, filename in (
        ("p95_ttft_ms", "Measured p95 TTFT (ms), mean of rounds", "ttft.svg"),
        ("goodput", "Measured goodput (requests/s), mean of rounds", "goodput.svg"),
    ):
        groups = [
            (f"{w} @ {rate}/s", {r["policy"]: r[key] for r in aggregates if (r["workload"], r["rate"]) == (w, rate)})
            for w, rate, _ in CONDITIONS
        ]
        bars(out / filename, title, [(label, vals) for label, vals in groups if vals])
    bands = ("64–159", "160–255", "256–351", "352–448")
    band_groups = []
    for i, band in enumerate(bands):
        vals = {}
        for p in POLICIES:
            values = sorted(p4[i, p])
            if values:
                vals[p] = values[math.ceil(0.95 * len(values)) - 1]
        if vals:
            band_groups.append((band, vals))
    bars(out / "p4-output-bands.svg", "P4 measured pooled p95 end-to-end latency (ms), by output tokens", band_groups)
    result = {
        "gate_pass": not errors,
        "expected_cells": 52,
        "validated_cells": len(rows),
        "completed_requests": completed,
        "max_gateway_cpu_percent": peak_cpu,
        "max_cache_gap_percentage_points": peak_gap,
        "max_paired_send_delta_ms": max_send_delta,
        "errors": errors,
        "warnings": warnings,
        "commit": args.commit,
    }
    (out / "validation.json").write_text(json.dumps(result, indent=2) + "\n")
    lines = [
        "# Report 04 — Cost-aware routing",
        "",
        f"**{'PASS' if not errors else 'INCOMPLETE / FAILED AUDIT'}** — "
        f"{len(rows)}/52 audited cells, {completed:,}/83,200 completed requests.",
        "",
        "## Question and setup",
        "",
        "Does reserving estimated prefill/decode work improve routing relative to request count and prefix locality? "
        "Two RTX PRO 6000 Blackwell Max-Q GPUs, Qwen3-8B, vLLM 0.34.0, 192k cache tokens per replica; "
        "α=0.1, βp=0.07256 and βd=1.27 ms/token. The simulator selected α on P2/P3 only before the main runs. "
        "See [preregistered predictions](04-preregistered-predictions.md). SLO 1,000 ms TTFT / 40 ms TPOT; "
        "1,600 open-loop requests per cell; caches reset between cells. "
        "Goodput is successful SLO-meeting requests per full benchmark second.",
        "",
        "## Gate audit",
        "",
        f"Peak gateway CPU: {peak_cpu:.2f}% of one core. Maximum per-replica cache gap: {peak_gap:.2f} pp. "
        f"Maximum observed paired relative send-time deviation vs reference policy: {max_send_delta:.2f} ms. "
        "No speedup is required.",
        *[f"- ERROR: {e}" for e in errors],
        *[f"- WARNING: {e}" for e in warnings],
        "",
        "## Measured individual rounds",
        "",
        "| Workload | Offered | Policy | Round | Achieved req/s | Achieved/offered | Client span/offer window | "
        "Hit % | p50 TTFT ms | p95 TTFT ms | p95 TPOT ms | Goodput req/s | Good % | Peak CPU % | Completed | Failed |",
        "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        lines.append(
            f"| {r['workload']} | {r['rate']} | {r['policy']} | {r['round']} | {r['achieved_rate']:.2f} | "
            f"{r['achieved_over_offered']:.3f} | {r['client_span_over_offer_window']:.3f} | {r['hit_pct']:.1f} | "
            f"{r['p50_ttft_ms']:.1f} | {r['p95_ttft_ms']:.1f} | {r['p95_tpot_ms']:.1f} | {r['goodput']:.2f} | "
            f"{r['good_pct']:.1f} | {r['cpu_peak_pct']:.1f} | {r['completed']} | {r['failed']} |"
        )
    lines += [
        "",
        "## Measured versus simulated",
        "",
        "Means of per-round statistics, not pooled percentiles. SIMULATED values are frozen; GPU values are measured.",
        "",
        "| Workload | Rate | Policy | Rounds | GPU hit % | SIM hit % | GPU req/s | SIM req/s | "
        "GPU p95 TTFT ms | SIM p95 TTFT ms | GPU goodput | SIM goodput |",
        "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    predictions = {}
    for f in ("high-rate.csv", "moderate-rate.csv", "p4-control.csv"):
        for r in read_csv(args.predictions_dir / f):
            predictions[r["workload"], float(r["offered_req_s"]), r["policy"]] = r
    for r in aggregates:
        s = predictions[r["workload"], r["rate"], r["policy"]]
        lines.append(
            f"| {r['workload']} | {r['rate']} | {r['policy']} | {r['rounds']} | {r['hit_pct']:.1f} | "
            f"{float(s['hit']) * 100:.1f} | {r['achieved_rate']:.2f} | {float(s['req_s']):.2f} | "
            f"{r['p95_ttft_ms']:.1f} | {float(s['p95_ttft']):.1f} | {r['goodput']:.2f} | {float(s['goodput']):.2f} |"
        )
    lines += ["", "## Comparison and controls", ""]
    for w, rate, rounds in CONDITIONS:
        g = {r["policy"]: r for r in aggregates if (r["workload"], r["rate"]) == (w, rate) and r["rounds"] == rounds}
        if "cost-aware" in g:
            c = g["cost-aware"]
            for base in ("prefix-aware", "least-request"):
                if base in g and g[base]["p95_ttft_ms"] > 0:
                    b = g[base]
                    lines.append(
                        f"- {w} @ {rate}/s: cost-aware vs {base}: "
                        f"p95 TTFT {(c['p95_ttft_ms'] / b['p95_ttft_ms'] - 1) * 100:+.1f}%; "
                        f"goodput {c['goodput'] - b['goodput']:+.2f} req/s; "
                        f"hit share {c['hit_pct'] - b['hit_pct']:+.2f} pp."
                    )
    lines += ["", "## Figures", ""]
    for f in ("ttft.svg", "goodput.svg", "p3-reserved-work.svg", "p4-output-bands.svg"):
        if (out / f).exists():
            lines.append(f"![{f}]({f})")
    lines += [
        "",
        "## Limits and reproduction",
        "",
        "Single model, hardware class and engine configuration; only three high/control repetitions and one moderate "
        "repetition. The simulator approximates scheduling and per-token costs; it is not a calibrated absolute tail "
        "predictor. P4 uses random mixed input/output lengths, not a realistic correlated dataset. Compare relative "
        "send-time deviations rather than assuming measured send timestamps are identical. Achieved rate includes "
        "drain; offered rate is not throughput. Negative comparisons are valid measurements; "
        "do not reinterpret the gate as a speedup requirement.",
        "",
        f"Checkout `{args.commit}`, use `deploy/slurm/week4-cost.sbatch` and the frozen preregistration. "
        "The sanitized run directories contain manifest, expected-results, events, per-request latency/timing "
        "arrays, before/after route snapshots, workload metadata and CPU samples. "
        "Recreate with `benchmarks/week4_report.py`.",
        "",
    ]
    (out / "04-cost-routing.md").write_text("\n".join(lines))
    print(json.dumps(result, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
