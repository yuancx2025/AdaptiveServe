"""Writes a prompt file whose prompts share prefixes, for
`vllm bench serve --dataset-name custom`.

    python benchmarks/prefix_workload.py --tokenizer Qwen/Qwen3-8B --revision <sha> \
        --prefixes 80 --zipf 1.1 --requests 1600 --seed 1 --out P3_r1.jsonl

Each prompt is one of --prefixes long prefixes followed by a suffix of its own.
With --zipf 0 every prefix is used equally often, in random order. Otherwise
the prefix of rank r is drawn with weight 1 / r^zipf, so a few are hot. The
same seed gives the same file, so paired runs can send the same prompts.

Prompts are made of English-like words that are one token each, so every
prompt has exactly --prefix-len + --suffix-len tokens. The script checks this.
Prints the average number of bytes per token: the gateway sizes its prefix
index in bytes, the engines size their caches in tokens.

Needs `transformers`, which the vLLM environment has.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from pathlib import Path


def sequence(prefixes: int, zipf: float, requests: int, seed: int) -> list[int]:
    """Which prefix each request uses, in sending order."""
    rng = random.Random(seed)
    if zipf:
        weights = [1 / (rank + 1) ** zipf for rank in range(prefixes)]
        return rng.choices(range(prefixes), weights, k=requests)
    order = [i % prefixes for i in range(requests)]
    rng.shuffle(order)
    return order


def word_tokens(tokenizer) -> list[int]:
    """Tokens that are a space and a lowercase word, and that the tokenizer
    produces again when it reads that word. Text made of them keeps its
    length in tokens."""
    words = []
    for token in range(tokenizer.vocab_size):
        text = tokenizer.decode([token])
        if re.fullmatch(r" [a-z]{3,10}", text) and tokenizer.encode(text, add_special_tokens=False) == [token]:
            words.append(token)
    return words


def prompts(tokenizer, order: list[int], prefix_len: int, suffix_len: int, seed: int) -> list[str]:
    rng = random.Random(f"text-{seed}")  # str seeds are stable across Python versions
    words = word_tokens(tokenizer)
    if len(words) < 1000:
        raise ValueError(f"only {len(words)} one-token words in this tokenizer: prompts would repeat by accident")
    prefixes = [rng.choices(words, k=prefix_len) for _ in range(max(order) + 1)]
    return [tokenizer.decode(prefixes[i] + rng.choices(words, k=suffix_len)) for i in order]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tokenizer", required=True)
    ap.add_argument("--revision")
    ap.add_argument("--prefixes", type=int, required=True)
    ap.add_argument("--zipf", type=float, default=0.0, help="popularity skew (0 = every prefix equally often)")
    ap.add_argument("--prefix-len", type=int, default=3072, help="tokens")
    ap.add_argument("--suffix-len", type=int, default=192, help="tokens")
    ap.add_argument("--requests", type=int, required=True)
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    from transformers import AutoTokenizer  # slow to import, and absent outside the vLLM environment

    tokenizer = AutoTokenizer.from_pretrained(args.tokenizer, revision=args.revision)
    order = sequence(args.prefixes, args.zipf, args.requests, args.seed)
    texts = prompts(tokenizer, order, args.prefix_len, args.suffix_len, args.seed)
    want = args.prefix_len + args.suffix_len
    wrong = sum(len(tokenizer.encode(t, add_special_tokens=False)) != want for t in texts)
    if wrong:
        sys.exit(f"{wrong} of {len(texts)} prompts are not {want} tokens long")
    with args.out.open("w") as f:
        for text in texts:
            f.write(json.dumps({"prompt": text}) + "\n")
    size = sum(len(t.encode()) for t in texts)
    print(f"{size / (len(texts) * want):.3f}")


if __name__ == "__main__":
    main()
