"""Audit the frozen Week 4 GPU-5 matrix and render only measured results.

Run on sanitized run directories, not the private server logs. No GPU required.
An incomplete or failed audit produces a draft and exits nonzero.

--warmup-seconds adds post-hoc tables (post-hoc.md, post-hoc-cells.csv) that
explain the preregistered results. It changes none of the other outputs.
"""

from __future__ import annotations

import argparse
import csv
import html
import itertools
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from functools import partial
from pathlib import Path

POLICIES = ("round-robin", "least-request", "prefix-aware", "cost-aware")
CONDITIONS = (("P2", 13, 3), ("P3", 13, 3), ("P2", 8, 1), ("P1", 13, 3), ("P4", 5, 3))
COLORS = ("#8b95a5", "#e09f3e", "#3479a9", "#208265")
TTFT_SLO_MS, TPOT_SLO_MS = 1000, 40
CUTOFFS_S = (0, 15, 20, 30, 45, 60)
SLOW_TTFT_MS = (300, 1000)
P4_BANDS = ((64, 191), (192, 319), (320, 448))
P4_WINDOW_S = 30
PAIRS = (("cost-aware", "prefix-aware"), ("cost-aware", "least-request"), ("prefix-aware", "least-request"))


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


def percentile(values, q):
    """Linear interpolation, as in numpy and so in vLLM's own percentiles."""
    ordered = sorted(values)
    if not ordered:
        raise ValueError("no values")
    at = (len(ordered) - 1) * q / 100
    low = math.floor(at)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (at - low)


def send_offsets(result):
    first = min(result["start_times"])
    return [t - first for t in result["start_times"]]


def after_warmup(result, warmup_seconds, *, ttft_slo_ms=TTFT_SLO_MS, tpot_slo_ms=TPOT_SLO_MS):
    """Statistics of the requests sent at least `warmup_seconds` after the first.

    `result` is one `vllm bench serve --save-detailed` JSON. A cutoff of 0 gives
    vLLM's own p95 TTFT and goodput. Goodput divides by the run's duration after
    the cutoff. A failed request counts as sent, never as good, and has no TTFT:
    vLLM records 0 for it, which would lower the percentiles.
    """
    if warmup_seconds < 0:
        raise ValueError("the warm-up cannot be negative")
    span = result["duration"] - warmup_seconds
    sent = good = 0
    ttfts, latencies = [], []
    columns = (send_offsets(result), *(result[k] for k in ("ttfts", "latencies", "output_lens", "errors")))
    for offset, ttft, latency, tokens, error in zip(*columns, strict=True):
        if offset < warmup_seconds:
            continue
        sent += 1
        if error:
            continue
        ttfts.append(ttft * 1000)
        latencies.append(latency)
        tpot = (latency - ttft) / (tokens - 1) * 1000 if tokens > 1 else 0
        good += ttft * 1000 <= ttft_slo_ms and tpot <= tpot_slo_ms
    if not ttfts:
        raise ValueError(f"no completed request was sent after {warmup_seconds} s")
    return {
        "sent": sent,
        "p50_ttft_ms": percentile(ttfts, 50),
        "p95_ttft_ms": percentile(ttfts, 95),
        "goodput": good / span,
        "good_pct": 100 * good / sent,
        "mean_latency_s": statistics.mean(latencies),
        "mean_in_flight": sum(latencies) / span,
    }


def cold_start_share(result, warmup_seconds, slow_ttft_ms):
    """How many of the slow requests were sent before the cutoff, and when the last slow one was sent."""
    slow = [t for t, ttft in zip(send_offsets(result), result["ttfts"], strict=True) if ttft * 1000 > slow_ttft_ms]
    return {
        "slow": len(slow),
        "slow_cold": sum(t < warmup_seconds for t in slow),
        "last_slow_sent_s": max(slow, default=None),
    }


def route_reasons(before, after):
    """Requests per routing reason during a cell, from its two /debug/workers snapshots."""
    counts = Counter()
    for snapshot, sign in ((after, 1), (before, -1)):
        for worker in snapshot["workers"]:
            for reason, n in worker["prefix"].get("reasons", {}).items():
                counts[reason] += sign * n
    return counts


def paired_differences(ours, base, *, relative):
    """`ours` minus `base` for each round, in percent of `base` if relative."""
    return [(a / b - 1) * 100 if relative else a - b for a, b in zip(ours, base, strict=True)]


def p95_ttft_by_output_band(result):
    pairs = list(zip(result["output_lens"], result["ttfts"], strict=True))
    return [percentile([t * 1000 for n, t in pairs if low <= n <= high], 95) for low, high in P4_BANDS]


def median_ttft_by_window(result, window_seconds=P4_WINDOW_S):
    windows = defaultdict(list)
    for offset, ttft in zip(send_offsets(result), result["ttfts"], strict=True):
        windows[int(offset // window_seconds)].append(ttft * 1000)
    return {i: statistics.median(windows[i]) for i in sorted(windows)}


def md_table(header, rows):
    lines = ["| " + " | ".join(header) + " |", "|---" * len(header) + "|"]
    return [*lines, *("| " + " | ".join(str(c) for c in row) + " |" for row in rows), ""]


def rounds(cells, w, rate, policy, value):
    """`value(cell)` for each round of one configuration, in round order."""
    return [value(cells[key]) for key in sorted(cells) if key[:3] == (w, rate, policy)]


def mean_of(cells, w, rate, policy, value):
    return statistics.mean(rounds(cells, w, rate, policy, value))


def window_stat(name, cutoff):
    return lambda cell: cell["windows"][cutoff][name]


def warmup_tables(cells, cutoffs, warmup):
    lines = [f"## Full run against after {warmup:g} s", ""]
    for name, label, digits in (("p95_ttft_ms", "p95 TTFT (ms)", 0), ("goodput", "Goodput (req/s)", 2)):
        rows = [
            [
                f"{w} @ {rate}",
                span,
                *(f"{mean_of(cells, w, rate, p, window_stat(name, c)):,.{digits}f}" for p in POLICIES),
            ]
            for w, rate, _ in CONDITIONS
            for span, c in (("full run", 0), (f"after {warmup:g} s", warmup))
        ]
        lines += md_table([label, "Requests", *POLICIES], rows)

    def share(cell, ms):
        s = cold_start_share(cell["result"], warmup, ms)
        return f"{s['slow_cold']}/{s['slow']} ({s['last_slow_sent_s']:.1f} s)" if s["slow"] else "0/0"

    lines += [
        f"## Slow requests sent in the first {warmup:g} s",
        "",
        "Each round: sent before the cutoff / all slow requests (send time of the last slow one).",
        "",
    ]
    for ms in SLOW_TTFT_MS:
        rows = [
            [f"{w} @ {rate}", *("; ".join(rounds(cells, w, rate, p, partial(share, ms=ms))) for p in POLICIES)]
            for w, rate, _ in CONDITIONS
        ]
        lines += md_table([f"TTFT > {ms} ms", *POLICIES], rows)

    rows = [
        [
            f"{w} @ {rate}",
            p,
            *(f"{mean_of(cells, w, rate, p, window_stat('p95_ttft_ms', c)):,.0f}" for c in cutoffs),
        ]
        for w, rate, _ in CONDITIONS
        for p in POLICIES
    ]
    return [
        *lines,
        "## p95 TTFT (ms) at each cutoff",
        "",
        *md_table(["Workload", "Policy", *(f"{c:g} s" for c in cutoffs)], rows),
    ]


def paired_table(cells, warmup):
    metrics = (
        ("p95 TTFT, full run", window_stat("p95_ttft_ms", 0), "ms"),
        (f"p95 TTFT, after {warmup:g} s", window_stat("p95_ttft_ms", warmup), "ms"),
        ("goodput, full run", window_stat("goodput", 0), "req/s"),
        ("cache hits, full run", lambda cell: cell["hit_pct"], "pp"),
    )
    rows = []
    for (w, rate, n), (policy, base), (label, value, unit) in itertools.product(CONDITIONS, PAIRS, metrics):
        ours, theirs = (rounds(cells, w, rate, p, value) for p in (policy, base))
        latency = unit == "ms"  # shown in percent, and lower is better
        diffs = paired_differences(ours, theirs, relative=latency)
        better = sum(d < 0 if latency else d > 0 for d in diffs)
        gap, spread = statistics.mean(ours) - statistics.mean(theirs), max(theirs) - min(theirs)
        digits = 1 if latency else 2
        rows.append(
            [
                f"{w} @ {rate}",
                f"{policy} vs {base}",
                label,
                *(f"{d:+.1f}%" if latency else f"{d:+.2f}" for d in diffs),
                *["–"] * (3 - n),
                f"{better}/{n}",
                f"{gap:+,.{digits}f} {unit}",
                f"{spread:,.{digits}f} {unit}" if n > 1 else "–",
            ]
        )
    header = ["Workload", "Policies", "Metric", "Round 1", "Round 2", "Round 3", "Better in", "Mean gap", "Range"]
    return [
        "## Policies paired by round",
        "",
        "Rounds share prompts and arrival times, so each round compares like with like. Differences are the first "
        "policy minus the second. Range is the second policy's largest round minus its smallest.",
        "",
        *md_table(header, rows),
    ]


def diversion_table(cells, params, warmup):
    rows = []
    for w, rate, _ in CONDITIONS:
        for p in ("prefix-aware", "cost-aware"):
            diverted, unmatched = (
                rounds(cells, w, rate, p, lambda cell, reason=r: cell["reasons"][reason]) for r in ("load", "no_match")
            )
            latency, in_flight = (
                mean_of(cells, w, rate, p, window_stat(name, warmup)) for name in ("mean_latency_s", "mean_in_flight")
            )
            rows.append(
                [
                    f"{w} @ {rate}",
                    p,
                    ", ".join(map(str, diverted)),
                    f"{statistics.mean(diverted):.1f}",
                    ", ".join(map(str, unmatched)),
                    f"{latency:.2f}",
                    f"{in_flight:.1f}",
                ]
            )
    header = [
        "Workload",
        "Policy",
        "Diverted, each round",
        "Mean",
        "No cached prefix, each round",
        f"Mean latency after {warmup:g} s (s)",
        f"Mean in flight after {warmup:g} s, both replicas",
    ]
    alpha, beta_p, beta_d, prefix, suffix, output = (
        number(params, k) for k in ("alpha", "beta_p", "beta_d", "prefix_len", "suffix_len", "output_len")
    )
    saved, queued = beta_p * prefix, alpha * (beta_p * suffix + beta_d * output)
    return [
        "## Requests diverted from their cached replica for load",
        "",
        "Requests per cell, from the route snapshots taken before and after it.",
        "",
        *md_table(header, rows),
        f"On the P1–P3 request shape a cached prefix saves {beta_p:g} × {prefix:g} = {saved:.1f} ms-equivalent. "
        f"Each queued cache hit adds {alpha:g} × ({beta_p:g} × {suffix:g} + {beta_d:g} × {output:g}) = {queued:.1f}. "
        "Cost-aware therefore leaves a cached replica only when it holds about "
        f"{saved / queued:.0f} more requests than the other one.",
        "",
    ]


def p4_tables(cells):
    p4 = next((w, rate) for w, rate, _ in CONDITIONS if w == "P4")
    rows = []
    for p in POLICIES:
        by_band = zip(*rounds(cells, *p4, p, lambda cell: p95_ttft_by_output_band(cell["result"])), strict=True)
        rows.append([p, *(f"{statistics.mean(values):,.0f}" for values in by_band)])
    lines = [
        "## P4 by output length",
        "",
        "p95 TTFT (ms) of the requests in each band, mean of rounds.",
        "",
        *md_table(["Policy", *(f"{low}–{high} tokens" for low, high in P4_BANDS)], rows),
        f"## P4 median TTFT (ms) by {P4_WINDOW_S} s window of send time",
        "",
    ]
    theirs, ours = (
        rounds(cells, *p4, p, lambda cell: median_ttft_by_window(cell["result"]))
        for p in ("least-request", "cost-aware")
    )
    starts = sorted({k for windows in (*theirs, *ours) for k in windows})
    rows = []
    for i, (base, cost) in enumerate(zip(theirs, ours, strict=True), 1):
        both = base.keys() & cost.keys()
        higher = f"{sum(cost[k] > base[k] for k in both)}/{len(both)}"
        for p, windows, count in (("least-request", base, ""), ("cost-aware", cost, higher)):
            rows.append([i, p, *(f"{windows[k]:,.0f}" if k in windows else "–" for k in starts), count])
    return lines + md_table(
        ["Round", "Policy", *(f"{k * P4_WINDOW_S} s" for k in starts), "Cost-aware higher in"], rows
    )


def post_hoc(out, cells, params, warmup):
    """Write the post-hoc tables. `cells` maps (workload, rate, policy, round) to an audited
    cell: `result` (the vLLM JSON), `reasons` (route_reasons) and `hit_pct`."""
    cutoffs = sorted({*CUTOFFS_S, warmup})
    cells = {
        key: {**cell, "windows": {c: after_warmup(cell["result"], c) for c in cutoffs}} for key, cell in cells.items()
    }
    write_csv(
        out / "post-hoc-cells.csv",
        [
            {"workload": w, "rate": rate, "policy": p, "round": n, "cutoff_s": f"{c:g}", **cell["windows"][c]}
            for (w, rate, p, n), cell in sorted(cells.items(), key=lambda item: item[0])
            for c in cutoffs
        ],
    )
    lines = [
        "# Week 4 post-hoc tables",
        "",
        "**Post-hoc: none of this was preregistered.** It explains the full-run results in "
        "[Report 04](../04-cost-routing.md) and does not replace them. "
        f"Written by `benchmarks/week4_report.py --warmup-seconds {warmup:g}`. Do not edit by hand.",
        "",
        "Means are means of per-round statistics. A cutoff keeps the requests sent at least that long after the "
        "first one, and goodput divides by the run time after it. Every cell at every cutoff is in "
        "[post-hoc-cells.csv](post-hoc-cells.csv).",
        "",
        *warmup_tables(cells, cutoffs, warmup),
        *paired_table(cells, warmup),
        *diversion_table(cells, params, warmup),
        *p4_tables(cells),
    ]
    (out / "post-hoc.md").write_text("\n".join(lines))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("runs", nargs="+", type=Path)
    ap.add_argument("--output", required=True, type=Path)
    ap.add_argument("--predictions-dir", required=True, type=Path)
    ap.add_argument("--job-status", required=True, type=Path, help="sacct -X -n -P -o State,ExitCode")
    ap.add_argument("--commit", required=True, help="Exact preregistered checkout SHA")
    ap.add_argument(
        "--warmup-seconds",
        type=float,
        help="Also write post-hoc tables that leave out requests sent before this many seconds",
    )
    args = ap.parse_args()
    out = args.output
    out.mkdir(parents=True, exist_ok=True)
    exp = expected()
    errors, warnings, rows, observed, paired = [], [], [], set(), {}
    trace_source = None
    p4 = defaultdict(list)
    audited = {}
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
                if args.warmup_seconds is not None:
                    audited[w, rate, policy, round_] = {
                        "result": {k: v for k, v in result.items() if k != "itls"},
                        "reasons": route_reasons(b, a),
                        "hit_pct": cells["hit_pct"],
                    }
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
    if args.warmup_seconds is not None:
        if errors:
            print("post-hoc tables not written: the audit failed", file=sys.stderr)
        else:
            post_hoc(out, audited, params, args.warmup_seconds)
    print(json.dumps(result, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
