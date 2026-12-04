"""Turn `vllm bench serve --save-result` JSON files into one CSV table.

    python benchmarks/summarize.py experiments/raw/<run>/results -o experiments/raw/<run>/summary.csv

Key names differ slightly across vLLM versions, so missing columns are left
empty instead of failing.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

COLUMNS = [
    "completed", "max_concurrency", "request_rate", "duration",
    "request_throughput", "output_throughput", "total_token_throughput",
    "mean_ttft_ms", "median_ttft_ms", "p95_ttft_ms", "p99_ttft_ms",
    "mean_tpot_ms", "median_tpot_ms", "p95_tpot_ms",
    "mean_itl_ms", "median_itl_ms", "p95_itl_ms", "p99_itl_ms",
    "median_e2el_ms", "p95_e2el_ms",
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("results_dir", type=Path)
    ap.add_argument("-o", "--output", type=Path)
    args = ap.parse_args()

    files = sorted(p for p in args.results_dir.glob("*.json") if p.stem != "warmup")
    if not files:
        sys.exit(f"no result JSON in {args.results_dir}")

    out = open(args.output, "w", newline="") if args.output else sys.stdout
    writer = csv.writer(out)
    writer.writerow(["name", *COLUMNS])
    for f in files:
        data = json.loads(f.read_text())
        writer.writerow([f.stem, *(data.get(c, "") for c in COLUMNS)])
    if args.output:
        out.close()
        print(f"wrote {args.output} ({len(files)} runs)")


if __name__ == "__main__":
    main()
