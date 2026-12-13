"""Turn `vllm bench serve --save-result` JSON files into one CSV table, and
check that every run measured what it was meant to.

    python benchmarks/summarize.py experiments/raw/<run>/results --expect-output-len 128 \
        -o experiments/raw/<run>/summary.csv

`vllm bench serve` exits 0 even when some requests fail, so this exits 1 and
names the run when a run completed fewer requests than it sent, or (with
--expect-output-len) produced the wrong number of output tokens per request.
Key names differ slightly across vLLM versions: a missing column is left
empty, and a check that needs a missing key is skipped with a warning.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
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


def per_request(data: dict, key: str) -> float | None:
    total, completed = data.get(key), data.get("completed")
    if not isinstance(total, int | float) or not completed:
        return None
    return total / completed


def check(data: dict, expect_output_len: int | None) -> tuple[list[str], list[str]]:
    """Returns (problems, warnings) for one run."""
    problems, warnings = [], []
    completed, sent = data.get("completed"), data.get("num_prompts")
    if completed is None or sent is None:
        warnings.append("no completed/num_prompts: completeness not checked")
    elif completed < sent:
        problems.append(f"only {completed} of {sent} requests completed")
    if data.get("failed"):
        problems.append(f"{data['failed']} requests failed")
    if expect_output_len is not None:
        mean_out = per_request(data, "total_output_tokens")
        if mean_out is None:
            warnings.append("no total_output_tokens: output length not checked")
        elif abs(mean_out - expect_output_len) > LENGTH_TOLERANCE * expect_output_len:
            problems.append(f"{mean_out:.1f} output tokens per request, expected {expect_output_len}")
    return problems, warnings


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("results_dir", type=Path)
    ap.add_argument("-o", "--output", type=Path)
    ap.add_argument("--expect-output-len", type=int, help="output tokens every request should produce")
    args = ap.parse_args()

    files = sorted(p for p in args.results_dir.glob("*.json") if p.stem != "warmup")
    if not files:
        sys.exit(f"no result JSON in {args.results_dir}")

    out = open(args.output, "w", newline="") if args.output else sys.stdout
    writer = csv.writer(out)
    writer.writerow(["name", *COLUMNS, *DERIVED])
    bad = []
    for f in files:
        data = json.loads(f.read_text())
        means = (per_request(data, "total_input_tokens"), per_request(data, "total_output_tokens"))
        derived = ["" if m is None else round(m, 1) for m in means]
        writer.writerow([f.stem, *(data.get(c, "") for c in COLUMNS), *derived])
        problems, warnings = check(data, args.expect_output_len)
        for w in warnings:
            print(f"warning: {f.stem}: {w}", file=sys.stderr)
        for p in problems:
            print(f"INCOMPLETE: {f.stem}: {p}", file=sys.stderr)
        if problems:
            bad.append(f.stem)
    if args.output:
        out.close()
        print(f"wrote {args.output} ({len(files)} runs)")
    if bad:
        sys.exit(f"{len(bad)} of {len(files)} runs did not measure what they were meant to: {', '.join(bad)}")


if __name__ == "__main__":
    main()
