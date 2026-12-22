"""Measure bytes per token of the exact vLLM random dataset seeded for P4."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tokenizer", required=True)
    ap.add_argument("--requests", type=int, required=True)
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    from vllm.benchmarks.datasets import RandomDataset
    from vllm.tokenizers import get_tokenizer

    tokenizer = get_tokenizer(args.tokenizer, tokenizer_mode="auto")
    items = RandomDataset(random_seed=args.seed).sample(
        tokenizer=tokenizer, num_requests=args.requests, prefix_len=0,
        input_len=2048, output_len=256, range_ratio=0.75,
    )
    inputs, outputs = [r.prompt_len for r in items], [r.expected_output_len for r in items]
    if len(items) != args.requests or not all(isinstance(r.prompt, str) for r in items):
        sys.exit("P4 expects the requested number of text prompts")
    if not all(i + o <= 4096 for i, o in zip(inputs, outputs, strict=True)):
        sys.exit("P4 request exceeds the configured context limit")
    size = sum(len(r.prompt.encode("utf-8")) for r in items)
    digest = hashlib.sha256()
    for r in items:
        digest.update(json.dumps([r.prompt, r.prompt_len, r.expected_output_len]).encode() + b"\n")
    ratio = size / sum(inputs)
    args.out.write_text(json.dumps({
        "seed": args.seed, "requests": len(items), "input_lens": inputs,
        "expected_output_lens": outputs, "bytes_per_token": ratio,
        "request_fingerprint": digest.hexdigest(),
    }, indent=2) + "\n")
    # vLLM may log to stdout; the caller redirects output and reads this JSON.
    print(f"{ratio:.3f}")


if __name__ == "__main__":
    main()
