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

Runs named drill_* (failure drills) are reported but never rejected. Runs
named warmup* are left out.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from pathlib import Path

COLUMNS = [
    "num_prompts", "completed", "failed", "max_concurrency", "request_rate", "duration",
    "total_input_tokens", "total_output_tokens",
    "request_throughput", "output_throughput", "total_token_throughput",
    "mean_ttft_ms", "median_ttft_ms", "p95_ttft_ms", "p99_ttft_ms",
    "mean_tpot_ms", "median_tpot_ms", "p95_tpot_ms",
    "mean_itl_ms", "median_itl_ms", "p95_itl_ms", "p99_itl_ms",
    "median_e2el_ms", "p95_e2el_ms",
]
# Mean tokens per completed request, computed here.
DERIVED = ["mean_input_tokens", "mean_output_tokens"]
# --ignore-eos fixes the output length, but some vLLM versions count output
# tokens by re-tokenizing the text, which can be off by a token or two.
LENGTH_TOLERANCE = 0.01
# Predicted and counted cache-hit shares may differ by this much.
CACHE_TOLERANCE = 0.05


def per_request(data: dict, key: str) -> float | None:
    total, completed = data.get(key), data.get("completed")
    if not isinstance(total, int | float) or not completed:
        return None
    return total / completed


def check(
    data: dict, expect_output_len: int | None, expected_prompts: int | None = None
) -> tuple[list[str], list[str]]:
    """Returns (problems, warnings) for one run."""
    problems, warnings = [], []
    completed, sent = data.get("completed"), data.get("num_prompts")
    if expected_prompts is not None:
        if completed != expected_prompts:
            problems.append(f"expected {expected_prompts} completions, got {completed}")
        if sent is not None and sent != expected_prompts:
            problems.append(f"expected {expected_prompts} prompts, benchmark reports {sent}")
    elif completed is None or sent is None:
        warnings.append("no completed/num_prompts: completeness not checked")
    elif completed < sent:
        problems.append(f"only {completed} of {sent} requests completed")
    if data.get("failed"):
        problems.append(f"{data['failed']} requests failed")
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
            if snap["in_flight"]:
                problems.append(f"{wid} requests in flight at the {when}: {snap['in_flight']}")
        finished = Counter(w["outcomes"]) - Counter(start[wid]["outcomes"])
        routed[wid] = finished.total()
        not_ok.update({k: v for k, v in finished.items() if k != "ok"})
    if not_ok:
        problems.append("gateway outcomes other than ok: " + ", ".join(f"{k}={v}" for k, v in sorted(not_ok.items())))
    return routed, problems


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


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("results_dir", type=Path)
    ap.add_argument("-o", "--output", type=Path)
    ap.add_argument("--expect-output-len", type=int, help="output tokens every request should produce")
    ap.add_argument("--routes", type=Path, help="folder of <run>-before.json / <run>-after.json route snapshots")
    ap.add_argument("--expected-runs", type=Path, help="planned benchmark cells and prompt counts (CSV)")
    args = ap.parse_args()

    expected: dict[str, int] = {}
    if args.expected_runs:
        with args.expected_runs.open(newline="") as f:
            for row in csv.DictReader(f):
                name = row["name"]
                count = int(row["num_prompts"])
                if name in expected or count < 1:
                    sys.exit(f"invalid or duplicate planned benchmark: {name}")
                expected[name] = count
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
        problems, warnings = check(data, args.expect_output_len, expected_prompts)
        if expected and expected_prompts is None and not f.stem.startswith("drill_"):
            problems.append("result was not in the planned matrix")
        routed: dict[str, int] = {}
        cache: dict[str, float] = {}
        if args.routes:
            before, after = (args.routes / f"{f.stem}-{side}.json" for side in ("before", "after"))
            if before.exists() and after.exists():
                snapshots = json.loads(before.read_text()), json.loads(after.read_text())
                routed, route_problems = route_check(*snapshots)
                problems += route_problems
                cache, cache_warnings = cache_check(*snapshots)
                warnings += cache_warnings
                if expected_prompts is not None and sum(routed.values()) < expected_prompts:
                    problems.append(f"gateway recorded fewer than {expected_prompts} routed requests")
            else:
                message = "no route snapshots: routing not checked"
                (warnings if expected_prompts is None else problems).append(message)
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
