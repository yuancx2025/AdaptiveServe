"""Writes a workload for benchmarks/trace_client.py: which prompts to send, and when.

    python -m benchmarks.trace_workloads P2 --tokenizer Qwen/Qwen3-8B --revision <sha> \
        --requests 1600 --rate 13 --seed 1 --out runs/<run>/workload.jsonl

    P2   80 shared prefixes, equally popular: the prompts of Week 3's P2
    B8   bursts of eight requests, 5 ms apart, each burst on a prefix never seen
         before, so that seven must be routed before any engine reports the prefix
    U30  P2 with 50 prefixes, plus 30% chat requests of the same size that share
         nothing: the gateway cannot read those, but they push others out of the cache
    X    shared prefixes in Markdown, Python, JSON and Chinese, 80 in all. The
         other workloads use one-token words, which every tokenizer cuts alike

Arrivals are a Poisson process at --rate requests per second (for B8, bursts at
an eighth of it). A prompt has --prefix-len shared and --suffix-len unique
tokens; X can be a few tokens off, and a chat template adds its own. Lower
these and --prefixes for a small engine.

The same seed gives the same file. X takes its text from the files committed to
this repository, so it also depends on the commit.

Prints the number of tokens per prompt and the bytes per token, which sizes the
gateway's prefix index. Needs `transformers`, which the vLLM environment has.
"""

from __future__ import annotations

import argparse
import itertools
import json
import random
import subprocess
import sys
from pathlib import Path
from typing import Any

from benchmarks.cache_sim import arrival_times
from benchmarks.prefix_workload import prompts, sequence

PREFIXES = {"P2": 80, "U30": 50, "X": 80}  # B8 has one per burst
BURST, BURST_GAP = 8, 0.005  # requests, seconds
CHAT_SHARE = 0.3

REPOSITORY = Path(__file__).resolve().parent.parent
TEXTS = {"markdown": "*.md", "python": "*.py", "json": "*.json", "chinese": None}
TEXT_CHARS = 1 << 20  # stop collecting text of a kind here
# The large JSON files are lists of one number a thousand times over. Prefixes
# cut from those would be the same text, and share a cache entry by accident.
MAX_FILE_BYTES = 1 << 15


def send_times(name: str, requests: int, rate: float, seed: int) -> list[float]:
    """Seconds from the start. B8's bursts can overlap, so these are not sorted."""
    if name != "B8":
        return [ms / 1000 for ms in arrival_times(requests, rate, seed)]
    bursts = arrival_times(-(-requests // BURST), rate / BURST, seed)
    return [bursts[i // BURST] / 1000 + i % BURST * BURST_GAP for i in range(requests)]


def with_unique(prefixes: int, requests: int, seed: int) -> list[int]:
    """U30's order: the unique requests, spread at random, have prefixes of
    their own, numbered from `prefixes`."""
    n = round(CHAT_SHARE * requests)
    unique = set(random.Random(f"unique-{seed}").sample(range(requests), n))
    shared, fresh = iter(sequence(prefixes, 0, requests - n, seed)), itertools.count(prefixes)
    return [next(fresh if i in unique else shared) for i in range(requests)]


def repository_text(pattern: str, rng: random.Random) -> str:
    """Text of committed files only: what else lies around, such as runs/, is private."""
    listed = subprocess.run(
        ["git", "-C", str(REPOSITORY), "ls-files", "-z", pattern], capture_output=True, check=True, text=True
    )
    files = listed.stdout.split("\0")[:-1]
    rng.shuffle(files)
    text = ""
    for path in (REPOSITORY / file for file in files):
        if len(text) >= TEXT_CHARS:
            break
        if path.stat().st_size <= MAX_FILE_BYTES:
            text += path.read_text(encoding="utf-8")
    return text


def chinese_text(rng: random.Random) -> str:
    parts = (
        ("今天早上", "昨天晚上", "上个星期", "下雨的时候", "放假以后", "天亮之前", "吃过午饭", "去年冬天"),
        ("我的老师", "一位医生", "他的妹妹", "几个学生", "那位司机", "图书馆员", "邻居家的孩子", "年轻的工程师"),
        ("在学校里", "在火车站", "在河边", "在办公室", "在山顶上", "在厨房里", "在博物馆", "在机场"),
        ("认真地检查了", "偶然发现了", "重新整理了", "慢慢地画完了", "仔细阅读了", "带走了", "终于修好了", "买下了"),
        ("一台旧电脑", "三本历史书", "那封长信", "一张地图", "所有的照片", "一辆自行车", "两把雨伞", "一份实验报告"),
    )
    return "".join("{}，{}{}{}{}。".format(*map(rng.choice, parts)) for _ in range(20_000))


def cut(tokenizer, text: str, tokens: int, rng: random.Random) -> str:
    """About `tokens` tokens of the text, from a random place in its first half."""
    start = rng.randrange(len(text) // 2)
    ids = tokenizer.encode(text[start : start + 16 * tokens], add_special_tokens=False)[:tokens]
    return tokenizer.decode(ids).rstrip("\ufffd")  # left when the last token ends inside a character


def natural_prompts(tokenizer, order: list[int], prefix_len: int, suffix_len: int, seed: int) -> list[str]:
    """X: like prefix_workload.prompts(), but prefix p is text of kind p % 4 and
    the suffixes are other parts of the same text."""
    rng = random.Random(f"text-{seed}")
    texts = [repository_text(glob, rng) if glob else chinese_text(rng) for glob in TEXTS.values()]
    prefixes = [cut(tokenizer, texts[p % len(texts)], prefix_len, rng) for p in range(max(order) + 1)]
    return [prefixes[p] + cut(tokenizer, texts[p % len(texts)], suffix_len, rng) for p in order]


def build(
    name: str,
    tokenizer,
    *,
    requests: int,
    rate: float,
    seed: int,
    prefixes: int,
    prefix_len: int = 3072,
    suffix_len: int = 192,
    max_tokens: int = 64,
) -> list[dict[str, Any]]:
    """The workload's requests, in sending order. B8 ignores `prefixes`."""
    if name == "B8":
        order = [i // BURST for i in range(requests)]
    elif name == "U30":
        order = with_unique(prefixes, requests, seed)
    else:
        order = sequence(prefixes, 0, requests, seed)
    texts = (natural_prompts if name == "X" else prompts)(tokenizer, order, prefix_len, suffix_len, seed)
    times = send_times(name, requests, rate, seed)
    rows = []
    for n, i in enumerate(sorted(range(requests), key=times.__getitem__)):
        chat = name == "U30" and order[i] >= prefixes
        kind = list(TEXTS)[order[i] % len(TEXTS)] if name == "X" else "words"
        rows.append(
            {
                "id": f"{name}-s{seed}-{n:05d}",
                "at": times[i],
                "kind": "chat" if chat else "text",
                "group": f"{kind}-{order[i]}",
                "max_tokens": max_tokens,
                **({"messages": [{"role": "user", "content": texts[i]}]} if chat else {"prompt": texts[i]}),
            }
        )
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("name", choices=["P2", "B8", "U30", "X"])
    ap.add_argument("--tokenizer", required=True, help="the model's name or a directory with its tokenizer")
    ap.add_argument("--revision")
    ap.add_argument("--requests", type=int, required=True)
    ap.add_argument("--rate", type=float, required=True, help="average requests per second")
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--prefixes", type=int, help="shared prefixes (default 80, U30: 50; B8 has one per burst)")
    ap.add_argument("--prefix-len", type=int, default=3072, help="tokens")
    ap.add_argument("--suffix-len", type=int, default=192, help="tokens")
    ap.add_argument("--max-tokens", type=int, default=64, help="output tokens of every request")
    args = ap.parse_args()
    if args.name == "B8" and args.prefixes is not None:
        ap.error("B8 has one prefix per burst: --prefixes does not apply")

    from transformers import AutoTokenizer  # slow to import, and absent outside the vLLM environment

    tokenizer = AutoTokenizer.from_pretrained(args.tokenizer, revision=args.revision)
    rows = build(
        args.name,
        tokenizer,
        requests=args.requests,
        rate=args.rate,
        seed=args.seed,
        prefixes=args.prefixes or PREFIXES.get(args.name, 0),
        prefix_len=args.prefix_len,
        suffix_len=args.suffix_len,
        max_tokens=args.max_tokens,
    )
    texts = [r["prompt"] if r["kind"] == "text" else r["messages"][0]["content"] for r in rows]
    sizes = [len(tokenizer.encode(t, add_special_tokens=False)) for t in texts]
    if args.name != "X" and set(sizes) != {args.prefix_len + args.suffix_len}:
        sys.exit(f"prompts have {min(sizes)} to {max(sizes)} tokens, not {args.prefix_len + args.suffix_len}")
    with args.out.open("w") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")
    size = sum(len(t.encode()) for t in texts)
    print(
        f"{len(rows)} requests over {rows[-1]['at']:.0f} s, {min(sizes)} to {max(sizes)} tokens each, "
        f"{size / sum(sizes):.3f} bytes per token"
    )


if __name__ == "__main__":
    main()
