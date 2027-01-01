"""Turn `vllm bench serve --save-result` JSON files into one CSV table, and
check that every run measured what it was meant to.

    python benchmarks/summarize.py experiments/raw/<run>/results --expect-output-len 128 \
        -o experiments/raw/<run>/summary.csv

`vllm bench serve` exits 0 even when some requests fail, so this exits 1 and
names the run when a run completed fewer requests than it sent, or (with
--expect-output-len) produced the wrong number of output tokens per request.
Key names differ slightly across vLLM versions: a missing column is left
empty, and a check that needs a missing key is skipped with a warning.

With --routes DIR (a Week 2 job's routes/ folder), each run is also checked
against the gateway's /debug/workers snapshots taken just before and after it,
DIR/<run>-before.json and DIR/<run>-after.json (benchmarks/route_sampler.py
snapshot). The run is rejected if a worker changed health during it, if any
request was in flight at either end, or if the gateway finished any request
with an outcome other than ok. A routed_<worker> column counts the requests the
gateway finished on each worker during the run. Some `vllm bench serve`
versions send one test request before the measured ones, which adds one to
these counts; with vLLM 0.34.0 they equal the number of prompts.

If the gateway kept a prefix index (Week 3), three more sets of columns appear:
predicted_hit_<worker>, the share of prompt bytes the gateway expected that
worker to have cached; counted_hit_<worker>, the share of prompt tokens vLLM
found cached; and reason_<reason>, how many requests were routed for each
reason. A gap of more than 5 points between the two shares is a warning, not a
rejection: the run is valid, but the report has to explain the gap.

With --expected-runs FILE, require each planned result listed in the job's
expected-results.csv (name,num_prompts), including its snapshots when --routes
is used. The plan supplies the prompt count if vLLM omits it.

A gateway with --max-in-flight answers 429 to what does not fit (Week 5). A
planned run may declare that with a limit in the plan's max_in_flight column.
Then completed + rejected must equal the plan, the client and the gateway must
have counted the same number of rejections, and no worker may have held more
requests than the limit in any one-second sample. Every other failure still
rejects the run, and so does a 429 in a run without a declared limit.

With --warmup-seconds S, two more columns cover the requests sent S or more
seconds after the first: slo_share_after, the share of all of them that met both
SLOs, with a rejected or failed request as a miss, and p95_ttft_after_ms, of those
that were answered. They need the per-request arrays of --save-detailed.

Runs named drill_* (failure drills) are reported but never rejected. Runs
named warmup* are left out.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from collections import Counter
from pathlib import Path

COLUMNS = [
    "num_prompts", "completed", "failed", "max_concurrency", "request_rate", "duration",
    "total_input_tokens", "total_output_tokens",
    "request_throughput", "request_goodput", "output_throughput", "total_token_throughput",
    "mean_ttft_ms", "median_ttft_ms", "p95_ttft_ms", "p99_ttft_ms",
    "mean_tpot_ms", "median_tpot_ms", "p95_tpot_ms",
    "mean_itl_ms", "median_itl_ms", "p95_itl_ms", "p99_itl_ms",
    "median_e2el_ms", "p95_e2el_ms",
]
# Mean tokens per completed request, computed here.
DERIVED = ["mean_input_tokens", "mean_output_tokens", "offered_rate", "achieved_rate",
           "achieved_over_offered", "duration_over_offer_window", "goodput_share",
           "client_send_span_s", "client_span_over_offer_window"]
# --ignore-eos fixes the output length, but some vLLM versions count output
# tokens by re-tokenizing the text, which can be off by a token or two.
LENGTH_TOLERANCE = 0.01
# Predicted and counted cache-hit shares may differ by this much.
CACHE_TOLERANCE = 0.05


# How vLLM's client records a 429: by the reason phrase.
REJECTED = "Too Many Requests"


def client_rejections(data: dict) -> int:
    return sum(e == REJECTED for e in data.get("errors") or [])


def per_request(data: dict, key: str) -> float | None:
    total, completed = data.get(key), data.get("completed")
    if not isinstance(total, int | float) or not completed:
        return None
    return total / completed


def check(
    data: dict, expect_output_len: int | None, expected_prompts: int | None = None, rejected: int = 0
) -> tuple[list[str], list[str]]:
    """Returns (problems, warnings) for one run. `rejected` requests are not
    failures: the plan declared a limit for this run."""
    problems, warnings = [], []
    completed, sent = data.get("completed"), data.get("num_prompts")
    if expected_prompts is not None:
        if completed is None or completed + rejected != expected_prompts:
            also = f" and {rejected} rejections" if rejected else ""
            problems.append(f"expected {expected_prompts} completions, got {completed}{also}")
        if sent is not None and sent != expected_prompts:
            problems.append(f"expected {expected_prompts} prompts, benchmark reports {sent}")
    elif completed is None or sent is None:
        warnings.append("no completed/num_prompts: completeness not checked")
    elif completed < sent:
        problems.append(f"only {completed} of {sent} requests completed")
    if failed := (data.get("failed") or 0) - rejected:
        problems.append(f"{failed} requests failed")
    if expect_output_len is not None:
        mean_out = per_request(data, "total_output_tokens")
        if mean_out is None:
            message = "no total_output_tokens: output length not checked"
            (warnings if expected_prompts is None else problems).append(message)
        elif abs(mean_out - expect_output_len) > LENGTH_TOLERANCE * expect_output_len:
            problems.append(f"{mean_out:.1f} output tokens per request, expected {expect_output_len}")
    return problems, warnings


def route_check(before: dict, after: dict) -> tuple[dict[str, int], list[str]]:
    """Requests the gateway finished on each worker between two snapshots,
    and the problems that make the run invalid."""
    start = {w["id"]: w for w in before["workers"]}
    end = {w["id"]: w for w in after["workers"]}
    if start.keys() != end.keys():
        return {}, [f"workers changed during the run: {sorted(start)} -> {sorted(end)}"]
    routed: dict[str, int] = {}
    problems: list[str] = []
    not_ok: Counter[str] = Counter()
    for wid, w in end.items():
        if changes := w["transitions"] - start[wid]["transitions"]:
            problems.append(f"{wid} health transitions during the run: {changes}")
        for when, snap in (("start", start[wid]), ("end", w)):
            for field in ("reserved_prefill_tokens", "reserved_decode_tokens"):
                if snap.get(field, 0):
                    problems.append(f"{wid} {field} at the {when}: {snap[field]}")
            if snap["in_flight"]:
                problems.append(f"{wid} requests in flight at the {when}: {snap['in_flight']}")
        finished = Counter(w["outcomes"]) - Counter(start[wid]["outcomes"])
        routed[wid] = finished.total()
        not_ok.update({k: v for k, v in finished.items() if k != "ok"})
    if not_ok:
        problems.append("gateway outcomes other than ok: " + ", ".join(f"{k}={v}" for k, v in sorted(not_ok.items())))
    return routed, problems


def limit_check(before: dict, after: dict, limit: int, client: int, peaks: dict[str, float]) -> list[str]:
    """Whether the gateway enforced the limit that the plan declared, and
    counted the rejections that the client saw."""
    problems = []
    start, end = before.get("admission", {}), after.get("admission", {})
    if end.get("max_in_flight") != limit:
        problems.append(f"the plan says a limit of {limit}, the gateway had {end.get('max_in_flight')}")
        return problems
    counted = end["rejected"] - start.get("rejected", 0)
    if counted != client:
        problems.append(f"the gateway rejected {counted} requests, the client saw {client}")
    for column, most in peaks.items():
        if most > limit:
            problems.append(f"{column} was {most:g}, over the limit of {limit}")
    return problems


def percentile(values: list[float], q: float) -> float:
    """Linear interpolation, as in numpy and so in vLLM's own percentiles."""
    ordered = sorted(values)
    at = (len(ordered) - 1) * q / 100
    low = math.floor(at)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (at - low)


def after_warmup(data: dict, seconds: float, ttft_slo_ms: float, tpot_slo_ms: float) -> dict[str, float]:
    """The requests sent `seconds` or more after the first. The share is over
    all of them, so turning requests away cannot improve it by itself. A failed
    request has no first token: vLLM records 0 for it."""
    first = min(data["start_times"])
    columns = (data[k] for k in ("start_times", "ttfts", "latencies", "output_lens", "errors"))
    sent = good = 0
    ttfts = []
    for start, ttft, latency, tokens, error in zip(*columns, strict=True):
        if start - first < seconds:
            continue
        sent += 1
        if error:
            continue
        ttfts.append(ttft * 1000)
        tpot = (latency - ttft) / (tokens - 1) * 1000 if tokens > 1 else 0
        good += ttft * 1000 <= ttft_slo_ms and tpot <= tpot_slo_ms
    out: dict[str, float] = {}
    if sent:
        out["slo_share_after"] = round(good / sent, 4)
    if ttfts:
        out["p95_ttft_after_ms"] = round(percentile(ttfts, 95), 3)
    return out


def cache_check(before: dict, after: dict) -> tuple[dict[str, float], list[str]]:
    """Predicted and counted hit shares and route reasons between two
    snapshots, as extra columns, and a warning for each worker where the
    shares disagree. Empty if the gateway had no prefix index."""
    start = {w["id"]: w for w in before["workers"]}
    columns: dict[str, float] = {}
    reasons: Counter[str] = Counter()
    warnings: list[str] = []
    for w in after["workers"]:
        wid, then = w["id"], start.get(w["id"], {})
        if "prefix" not in w or "prefix" not in then:
            continue
        reasons += Counter(w["prefix"]["reasons"]) - Counter(then["prefix"]["reasons"])
        predicted = share(w["prefix"], then["prefix"], "matched_bytes", "prompt_bytes")
        counted = share(w.get("engine_cache", {}), then.get("engine_cache", {}), "hit_tokens", "query_tokens")
        if predicted is not None:
            columns[f"predicted_hit_{wid}"] = round(predicted, 4)
        if counted is not None:
            columns[f"counted_hit_{wid}"] = round(counted, 4)
        if predicted is None and counted is None:
            continue  # the worker served nothing
        if predicted is None or counted is None:
            warnings.append(f"{wid}: predicted and counted cache hits cannot be compared")
        elif abs(predicted - counted) > CACHE_TOLERANCE:
            warnings.append(f"{wid}: predicted {predicted:.1%} cached, vLLM counted {counted:.1%}")
    columns.update({f"reason_{k}": v for k, v in sorted(reasons.items())})
    return columns, warnings


def share(after: dict, before: dict, part: str, whole: str) -> float | None:
    values = [d.get(k) for d in (after, before) for k in (part, whole)]
    if any(v is None for v in values) or values[1] == values[3]:
        return None
    return (values[0] - values[2]) / (values[1] - values[3])


def rate_metrics(data: dict, expected_prompts: int | None, offered: float | None) -> list[float | str]:
    def positive(value):
        try:
            number = float(value)
            return number if math.isfinite(number) and number > 0 else None
        except (ValueError, TypeError):
            return None

    rate = positive(offered if offered is not None else data.get("request_rate"))
    duration = positive(data.get("duration"))
    sent = expected_prompts or data.get("num_prompts")
    completed = data.get("completed")
    achieved = completed / duration if duration and isinstance(completed, int) else None
    ratio = achieved / rate if achieved is not None and rate else None
    slowdown = duration * rate / sent if duration and rate and sent else None
    goodput = data.get("request_goodput")
    share = goodput * duration / sent if isinstance(goodput, int | float) and duration and sent else None
    # Absolute client clocks vary across processes; the first-to-last span
    # measures pacing independently of the final response's drain time.
    starts = data.get("start_times")
    span = max(starts) - min(starts) if isinstance(starts, list) and len(starts) > 1 else None
    span_ratio = span * rate / sent if span is not None and rate and sent else None
    values = (rate, achieved, ratio, slowdown, share, span, span_ratio)
    return [round(value, 6) if value is not None else "" for value in values]


IN_FLIGHT = "gw_in_flight"  # reported only for runs with a limit


def peak_work(events: Path, samples: Path) -> dict[str, dict[str, float]]:
    """One-second sampled maxima inside each measurement window (not instantaneous peaks)."""
    with events.open(newline="") as f:
        rows = list(csv.DictReader(f))
    begins = {r["detail"]: float(r["unix_time"]) for r in rows if r["event"] == "run_start"}
    ends = {r["detail"]: float(r["unix_time"]) for r in rows if r["event"] == "run_end"}
    result: dict[str, dict[str, float]] = {}
    with samples.open(newline="") as f:
        for row in csv.DictReader(f):
            t = float(row["unix_time"])
            for name, begin in begins.items():
                if name not in ends or not begin <= t <= ends[name]:
                    continue
                peaks = result.setdefault(name, {})
                for field in ("reserved_prefill_tokens", "reserved_decode_tokens", "running", "waiting", IN_FLIGHT):
                    value = row.get(field)
                    if value not in (None, ""):
                        key = f"peak_{field}_{row['worker']}"
                        peaks[key] = max(peaks.get(key, 0), float(value))
    # Process sampler files are per gateway instance. Only samples inside the
    # benchmark interval count, not startup or warmup.
    for name, begin in begins.items():
        cpu_file = events.parent / f"gateway-cpu-{name}.csv"
        if name not in ends or not cpu_file.exists():
            continue
        with cpu_file.open(newline="") as f:
            cpu = sorted(float(r["cpu_percent"]) for r in csv.DictReader(f)
                         if begin <= float(r["unix_time"]) <= ends[name])
        if cpu:
            result.setdefault(name, {}).update({
                "gateway_cpu_peak_percent": cpu[-1],
                "gateway_cpu_p95_percent": cpu[math.ceil(0.95 * len(cpu)) - 1],
            })
    return result


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("results_dir", type=Path)
    ap.add_argument("-o", "--output", type=Path)
    ap.add_argument("--expect-output-len", type=int, help="output tokens every request should produce")
    ap.add_argument("--routes", type=Path, help="folder of <run>-before.json / <run>-after.json route snapshots")
    ap.add_argument("--expected-runs", type=Path, help="planned benchmark cells and prompt counts (CSV)")
    ap.add_argument("--events", type=Path, help="measurement windows (events.csv)")
    ap.add_argument("--route-samples", type=Path, help="sampled worker work and engine gauges")
    ap.add_argument("--warmup-seconds", type=float, help="also report the requests sent this long after the first")
    ap.add_argument("--slo-ttft-ms", type=float, default=1000)
    ap.add_argument("--slo-tpot-ms", type=float, default=40)
    args = ap.parse_args()
    if bool(args.events) != bool(args.route_samples):
        ap.error("--events and --route-samples must be used together")
    peaks = peak_work(args.events, args.route_samples) if args.events else {}

    expected: dict[str, int] = {}
    offered_rates: dict[str, float] = {}
    output_lengths: dict[str, int] = {}
    limits: dict[str, int] = {}
    if args.expected_runs:
        with args.expected_runs.open(newline="") as f:
            for row in csv.DictReader(f):
                name = row["name"]
                count = int(row["num_prompts"])
                if name in expected or count < 1:
                    sys.exit(f"invalid or duplicate planned benchmark: {name}")
                expected[name] = count
                if row.get("offered_rate"):
                    offered_rates[name] = float(row["offered_rate"])
                if row.get("expect_output_len"):
                    output_lengths[name] = int(row["expect_output_len"])
                if row.get("max_in_flight"):
                    limits[name] = int(row["max_in_flight"])
        if not expected:
            sys.exit(f"no planned runs in {args.expected_runs}")

    files = sorted(p for p in args.results_dir.glob("*.json") if not p.stem.startswith("warmup"))
    if not files:
        sys.exit(f"no result JSON in {args.results_dir}")

    missing = sorted(expected.keys() - {f.stem for f in files})
    for name in missing:
        print(f"INCOMPLETE: {name}: no result JSON for planned run", file=sys.stderr)

    runs = []
    for f in files:
        data = json.loads(f.read_text())
        expected_prompts = expected.get(f.stem)
        limit = limits.get(f.stem)
        rejected = client_rejections(data) if limit else 0
        problems, warnings = check(data, output_lengths.get(f.stem, args.expect_output_len), expected_prompts, rejected)
        if f.stem in offered_rates:
            if data.get("request_rate") != offered_rates[f.stem]:
                problems.append("reported request rate differs from plan")
            if data.get("max_concurrency") is not None:
                problems.append("open-loop run unexpectedly had max_concurrency")
            if data.get("request_goodput") is None:
                problems.append("open-loop run missing request_goodput")
        if expected and expected_prompts is None and not f.stem.startswith("drill_"):
            problems.append("result was not in the planned matrix")
        routed: dict[str, int] = {}
        cache: dict[str, float] = {}
        work = peaks.get(f.stem, {})
        in_flight = {k: work.pop(k) for k in list(work) if IN_FLIGHT in k}
        if args.routes:
            before, after = (args.routes / f"{f.stem}-{side}.json" for side in ("before", "after"))
            if before.exists() and after.exists():
                snapshots = json.loads(before.read_text()), json.loads(after.read_text())
                routed, route_problems = route_check(*snapshots)
                problems += route_problems
                cache, cache_warnings = cache_check(*snapshots)
                warnings += cache_warnings
                if limit:
                    problems += limit_check(*snapshots, limit, rejected, in_flight)
                if expected_prompts is not None and sum(routed.values()) < expected_prompts - rejected:
                    problems.append(f"gateway recorded fewer than {expected_prompts - rejected} routed requests")
            else:
                message = "no route snapshots: routing not checked"
                (warnings if expected_prompts is None else problems).append(message)
        cache.update(work)
        if limit:
            cache.update({"max_in_flight": limit, "rejected": rejected, **in_flight})
        if args.warmup_seconds is not None:
            cache.update(after_warmup(data, args.warmup_seconds, args.slo_ttft_ms, args.slo_tpot_ms))
        runs.append((f.stem, data, routed, cache, problems, warnings))
    worker_ids = list(dict.fromkeys(w for _, _, routed, *_ in runs for w in routed))
    cache_columns = sorted({c for _, _, _, cache, *_ in runs for c in cache})

    out = open(args.output, "w", newline="") if args.output else sys.stdout
    writer = csv.writer(out)
    writer.writerow(["name", *COLUMNS, *DERIVED, *(f"routed_{w}" for w in worker_ids), *cache_columns])
    bad = []
    for name, data, routed, cache, problems, warnings in runs:
        means = (per_request(data, "total_input_tokens"), per_request(data, "total_output_tokens"))
        derived = ["" if m is None else round(m, 1) for m in means]
        derived += rate_metrics(data, expected.get(name), offered_rates.get(name))
        row = [name, *(data.get(c, "") for c in COLUMNS), *derived]
        writer.writerow([*row, *(routed.get(w, "") for w in worker_ids), *(cache.get(c, "") for c in cache_columns)])
        for w in warnings:
            print(f"warning: {name}: {w}", file=sys.stderr)
        drill = name.startswith("drill_")
        for p in problems:
            print(f"{'DRILL' if drill else 'INCOMPLETE'}: {name}: {p}", file=sys.stderr)
        if problems and not drill:
            bad.append(name)
    if args.output:
        out.close()
        print(f"wrote {args.output} ({len(files)} runs)")
    if bad or missing:
        sys.exit(f"benchmark evidence incomplete: {', '.join([*missing, *bad])}")


if __name__ == "__main__":
    main()
