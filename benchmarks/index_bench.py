"""What the event index costs: matching, applying and memory (step IX-1 of
docs/plans/kv-indexer.md). Standard library only, about a minute.

    python -m benchmarks.index_bench

Each worker's tree is filled with prompts of one length until it holds the
stated number of blocks, a third of every prompt shared by eight of them. Then,
one operation at a time:

    match    ObservedIndex, one worker, a prompt that is cached there in full
    pick     CacheView with a feed and in-flight guesses, all workers, as one
             routing decision asks it (reading the prompt is not included)
    store    the blocks of one new prompt, as one event
    remove   the same blocks again

A block is 64 tokens of 1 to 7 bytes, 256 bytes on average. The gateway looks
at the first 128 KiB of a prompt, so about 512 blocks is the longest match.
Times are of this machine, in one process with nothing else on its event loop.
Decoding an event is not included. Memory is what the trees keep, engine hashes
of 32 bytes included.
"""

from __future__ import annotations

import argparse
import gc
import json
import math
import random
import time
import tracemalloc
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from gateway.cacheview import CacheView
from gateway.kvindex import MAX_INDEXED_BYTES, Prompt, read_prompt
from gateway.observed import ObservedIndex

BLOCK_SIZE = 64
SHARED = 8  # prompts per shared beginning
TOKEN_BYTES = {n: bytes([97 + n % 26]) * (1 + n % 7) for n in range(26 * 7)}
LONGEST_BLOCK = BLOCK_SIZE * 7  # bytes
# workers, blocks per worker, prompt lengths in blocks. The first is our setup.
CASES = (
    (2, 3_000, (16, 64, 256, 1024)),
    (8, 3_000, (64, 1024)),
    (32, 3_000, (64, 1024)),
    (2, 30_000, (64, 1024)),
    (2, 100_000, (64, 1024)),
)


@dataclass(frozen=True)
class Cached:
    hashes: list[bytes]
    tokens: list[int]

    def prompt(self) -> Prompt:
        text = b"".join(TOKEN_BYTES[t] for t in self.tokens).decode()
        return read_prompt("/v1/completions", json.dumps({"prompt": text}).encode(), text=True)


def make_prompts(rng: random.Random, blocks: int, length: int) -> list[Cached]:
    """Prompts of `length` blocks that together have at least `blocks` distinct ones."""
    made: list[Cached] = []
    distinct, shared = 0, length // 3
    while distinct < blocks:
        start = Cached([rng.randbytes(32) for _ in range(shared)], _tokens(rng, shared))
        distinct += shared
        for _ in range(SHARED):
            own = length - shared
            made.append(
                Cached(start.hashes + [rng.randbytes(32) for _ in range(own)], start.tokens + _tokens(rng, own))
            )
            distinct += own
            if distinct >= blocks:
                break
    return made


def _tokens(rng: random.Random, blocks: int) -> list[int]:
    return rng.choices(range(len(TOKEN_BYTES)), k=blocks * BLOCK_SIZE)


def fill(index: ObservedIndex, worker: str, prompts: Iterable[Cached]) -> None:
    """Stores each prompt after the part of it that is there already. The index
    gets its own copy of every hash, as it does from decoded events, so that
    its memory can be traced."""
    copies: dict[bytes, bytes] = {}
    for p in prompts:
        known = 0
        while known < len(p.hashes) and p.hashes[known] in copies:
            known += 1
        copies |= {h: bytes(bytearray(h)) for h in p.hashes[known:]}
        hashes = [copies[h] for h in p.hashes]
        parent = hashes[known - 1] if known else None
        index.store(worker, hashes[known:], parent, p.tokens[known * BLOCK_SIZE :], BLOCK_SIZE)


def timed(do: Callable[..., object], *args: object) -> float:
    """In ms."""
    started = time.perf_counter_ns()
    do(*args)
    return (time.perf_counter_ns() - started) / 1e6


def p50_p99(times: list[float]) -> str:
    """By nearest rank."""
    ordered = sorted(times)
    return " / ".join(f"{ordered[math.ceil(q * len(ordered)) - 1]:.3f}" for q in (0.5, 0.99))


def measure(workers: int, blocks: int, length: int, rounds: int, rng: random.Random) -> list[str]:
    ids = [f"w{n}" for n in range(workers)]
    index = ObservedIndex(ids, TOKEN_BYTES)
    view = CacheView(ids, "in-flight", feed=index)
    # Every worker has the same prompts, so a pick finds a full match on each:
    # the most work it can be.
    cached = make_prompts(rng, blocks, length)
    for worker in ids:
        index.trust(worker, True)
        fill(index, worker, cached)
    held = index.snapshot(ids[0])["blocks"]
    asked = [p.prompt() for p in rng.sample(cached, min(len(cached), 50))]
    for p in asked[:16]:
        view.record(ids[0], p, 0)  # requests that are running
    for p in asked:
        found = index.match(ids[0], p)
        # The last block may be left out: the engine computes the last token anyway.
        assert min(p.size, MAX_INDEXED_BYTES) - found <= LONGEST_BLOCK, "a cached prompt must match"
    fresh = make_prompts(rng, 25 * length, length)

    def pick(p: Prompt) -> None:
        for worker in ids:
            view.match(worker, 0, p)

    gc.collect()
    match = [timed(index.match, ids[0], asked[n % len(asked)]) for n in range(rounds)]
    picks = [timed(pick, asked[n % len(asked)]) for n in range(rounds)]
    stores, removes = [], []
    for n in range(rounds // 4):
        p = fresh[n % len(fresh)]
        stores.append(timed(index.store, ids[0], p.hashes, None, p.tokens, BLOCK_SIZE))
        removes.append(timed(index.remove, ids[0], p.hashes[::-1]))
    assert index.snapshot(ids[0])["blocks"] == held, "what was stored must be gone again"
    return [str(workers), f"{held:,}", str(length), *map(p50_p99, (match, picks, stores, removes))]


def bytes_per_block(blocks: int, length: int, rng: random.Random) -> float:
    cached = make_prompts(rng, blocks, length)
    index = ObservedIndex(["w"], TOKEN_BYTES)
    gc.collect()
    tracemalloc.start()
    fill(index, "w", cached)
    gc.collect()
    kept = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    return kept / index.snapshot("w")["blocks"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--rounds", type=int, default=1000, help="matches per case; a quarter as many stores and removes")
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()
    rng = random.Random(args.seed)
    print("p50 / p99 in ms\n")
    print("| Workers | Blocks each | Prompt blocks | match | pick, all workers | store | remove |")
    print("| ---: |" + " ---: |" * 6)
    for workers, blocks, lengths in CASES:
        for length in lengths:
            print(f"| {' | '.join(measure(workers, blocks, length, args.rounds, rng))} |", flush=True)
    print("\n| Blocks | Prompt blocks | Bytes kept per block |\n| ---: | ---: | ---: |")
    for blocks, length in ((3_000, 64), (100_000, 64), (100_000, 1024)):
        print(f"| {blocks:,} | {length} | {bytes_per_block(blocks, length, rng):.0f} |", flush=True)


if __name__ == "__main__":
    main()
