"""Predicts the Week 3 benchmark. SIMULATED: no number here is a measurement.

    uv run python -m benchmarks.cache_sim validate   # against committed GPU runs
    uv run python -m benchmarks.cache_sim predict    # the Week 3 workloads

The routing is real: every simulated request goes through gateway.router, so a
prediction also exercises the policy that will run. Each engine's cache is the
mock worker's. Only time is modelled, one engine step at a time, in the way
vLLM schedules: a step gives each running request one token, then fills its
token budget with waiting prompts while there are free sequence slots.

    step time = BASE + PER_SEQ x running requests + prefill cost x prompt tokens

The constants come from runs on one GPU: time per output token at concurrency 1
and 16, and the time the prefix cache saved per cached token.

It cannot say how well the gateway's index matches vLLM's cache: here both
follow the same cache model. Only the GPU runs answer that.
"""

from __future__ import annotations

import argparse
import csv
import heapq
import json
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from statistics import median

import httpx

from benchmarks.prefix_workload import sequence
from gateway.kvindex import PrefixIndex
from gateway.proxy import Outcome, RequestState, Selection, Worker
from gateway.registry import Registry
from gateway.router import POLICIES, Affinity, Router
from mockworker.prefix_cache import BYTES_PER_TOKEN, PrefixCache

BASE_MS = 15.7
PER_SEQ_MS = 0.087
PREFILL_MS = 0.051  # per uncached prompt token
CLIENT_MS = 3.0  # from the end of one request to the next one's arrival at the engine
STEP_TOKENS = 8192  # vLLM's default budget on this GPU
SLOTS = 16
CACHE_BLOCKS = 3000  # of 64 tokens, per replica

RAW = Path("experiments/raw")


@dataclass
class Request:
    worker: Worker
    prompt: bytes
    sent: float
    output: int
    to_prefill: int = 0
    blocks: list[bytes] | None = None
    first_token: float | None = None
    selection: Selection | None = None  # kept until it finishes, so release() frees its work


class Engine:
    def __init__(self, cache_blocks: int, slots: int, prefill_ms: float) -> None:
        self.cache = PrefixCache(cache_blocks)
        self.slots, self.prefill_ms = slots, prefill_ms
        self.waiting: deque[Request] = deque()
        self.running: list[Request] = []
        self.busy = False

    def step(self) -> float:
        """Admits what fits and returns how long the next step takes."""
        while self.waiting and len(self.running) < self.slots:
            if sum(r.to_prefill for r in self.running) >= STEP_TOKENS:
                break
            r = self.waiting.popleft()
            r.blocks, r.to_prefill = self.cache.admit(r.prompt)
            self.running.append(r)
        budget = STEP_TOKENS
        for r in self.running:
            budget -= r.to_prefill == 0
        prefill = 0
        for r in self.running:
            if r.to_prefill and budget > 0:
                n = min(r.to_prefill, budget)
                r.to_prefill -= n
                budget -= n
                prefill += n
        return BASE_MS + PER_SEQ_MS * len(self.running) + self.prefill_ms * prefill

    def finish_step(self, now: float) -> list[Request]:
        """Gives every fully prefilled request a token; returns the finished ones."""
        done = []
        for r in self.running:
            if r.to_prefill == 0:
                if r.first_token is None:
                    r.first_token = now
                r.output -= 1
                if r.output == 0:
                    done.append(r)
        for r in done:
            self.running.remove(r)
            self.cache.free(r.blocks or [])
        return done


def simulate(
    policy: str,
    prompts: list[bytes],
    output: int,
    concurrency: int,
    workers: int = 2,
    cache_blocks: int = CACHE_BLOCKS,
    prefill_ms: float = PREFILL_MS,
    load_gap: int = Affinity.load_gap,
) -> dict[str, float]:
    ids = [f"w{i}" for i in range(workers)]
    registry = Registry([Worker(i, httpx.URL(f"http://{i}")) for i in ids])
    for i in ids:
        registry.record_probe(i, True, "simulated")
    capacity = max(cache_blocks, 1) * 64 * BYTES_PER_TOKEN
    router = Router(registry, policy, PrefixIndex(ids, capacity), Affinity(load_gap=load_gap))
    engines = {i: Engine(cache_blocks, SLOTS, prefill_ms) for i in ids}

    # Events at the same time: arrivals (0) before steps start (1), so requests
    # sent together can share a step.
    events: list[tuple[float, int, int, str, Request | None]] = []
    pending, n = iter(prompts), 0

    def push(at: float, kind: int, worker: str, request: Request | None = None) -> None:
        nonlocal n
        n += 1
        heapq.heappush(events, (at, kind, n, worker, request))

    def send(now: float) -> None:
        if (prompt := next(pending, None)) is None:
            return
        body = json.dumps({"prompt": prompt.decode()}).encode()
        selection = router.pick({"path": "/v1/completions"}, body)
        assert selection is not None
        request = Request(selection.worker, prompt, now, output, selection=selection)
        push(now + CLIENT_MS, 0, selection.worker.id, request)

    for _ in range(concurrency):
        send(0.0)
    ttfts: list[float] = []
    now = 0.0
    while events:
        now, kind, _, wid, request = heapq.heappop(events)
        engine = engines[wid]
        if kind == 0:
            assert request is not None
            engine.waiting.append(request)
            if not engine.busy:
                engine.busy = True
                push(now, 1, wid)
        elif kind == 1:
            push(now + engine.step(), 2, wid)
        else:
            for r in engine.finish_step(now):
                assert r.first_token is not None
                ttfts.append(r.first_token - r.sent)
                rs = RequestState("", "POST", "", 0, worker=r.worker, outcome=Outcome.OK, selection=r.selection)
                router.release(rs)
                router.record(rs)
                send(now)
            engine.busy = bool(engine.running or engine.waiting)
            if engine.busy:
                push(now, 1, wid)
    ttfts.sort()
    prefixes = [w["prefix"] for w in router.snapshot()["workers"]]
    queried = sum(e.cache.queried_tokens for e in engines.values())
    return {
        "hit": sum(e.cache.hit_tokens for e in engines.values()) / queried if queried else 0.0,
        "req_s": len(prompts) / now * 1000,
        "tok_s": len(prompts) * output / now * 1000,
        "p50_ttft": median(ttfts),
        "p95_ttft": ttfts[int(len(ttfts) * 0.95)],
        "load": sum(p["reasons"].get("load", 0) for p in prefixes) / len(prompts),
        "seconds": now / 1000,
    }


def text(kind: str, number: int, tokens: int) -> bytes:
    """Unique text of a given length in the mock cache's 4-byte tokens."""
    unit = f"{kind}{number:07d}".encode()
    return (unit * (tokens * BYTES_PER_TOKEN // len(unit) + 1))[: tokens * BYTES_PER_TOKEN]


def shared_prefix_prompts(order: list[int], prefix_len: int, suffix_len: int) -> list[bytes]:
    return [text("p", p, prefix_len) + text("s", i, suffix_len) for i, p in enumerate(order)]


def validate() -> None:
    """The model next to GPU runs. It was fitted to those marked *."""
    control, week2 = RAW / "week3-prefix-cache-control", RAW / "week2-replicas"
    shared = shared_prefix_prompts([0] * 320, 256, 256)
    cases = [
        ("one replica, c=1 *", week2, "A_c1", "round-robin", 20, 1, 1, None),
        ("one replica, c=16 *", week2, "A_c16", "round-robin", 320, 16, 1, None),
        ("one replica, c=32", week2, "A_c32", "round-robin", 640, 32, 1, None),
        ("one replica, c=64", week2, "A_c64", "round-robin", 1280, 64, 1, None),
        ("two, round robin, c=32", week2, "B_c32", "round-robin", 640, 32, 2, None),
        ("two, round robin, c=64", week2, "B_c64", "round-robin", 1280, 64, 2, None),
        ("cache off, c=16 *", control, "cache_off", "round-robin", 320, 16, 1, None),
        ("cache on, c=16 *", control, "cache_on", "round-robin", 320, 16, 1, shared),
    ]
    print(f"{'':26}{'output tok/s':>20}{'p50 TTFT ms':>20}{'p95 TTFT ms':>20}")
    print(f"{'':26}" + f"{'GPU':>10}{'sim':>10}" * 3)
    for label, run, stem, policy, count, c, workers, prompts in cases:
        with (run / "summary.csv").open(newline="") as f:
            rows = [r for r in csv.DictReader(f) if r["name"] == stem or r["name"].startswith(f"{stem}_r")]
        gpu = [median(float(r[k]) for r in rows) for k in ("output_throughput", "median_ttft_ms", "p95_ttft_ms")]
        blocks = CACHE_BLOCKS if prompts else 0
        prompts = prompts or [text("u", i, 512) for i in range(count)]
        s = simulate(policy, prompts, 128, c, workers, blocks)
        sim = (s["tok_s"], s["p50_ttft"], s["p95_ttft"])
        print(f"{label:26}" + "".join(f"{g:10.0f}{m:10.0f}" for g, m in zip(gpu, sim, strict=True)))


WORKLOADS = {"P1": (20, 0.0), "P2": (80, 0.0), "P3": (80, 1.1)}  # prefixes, zipf


def predict(prefill_ms: float, seeds: int, requests: int, concurrency: int, gaps: list[int]) -> None:
    print(f"SIMULATED, {prefill_ms} ms per uncached prompt token, {concurrency} clients, mean of {seeds} seeds")
    print(f"{'':30}{'hit %':>7}{'req/s':>8}{'p50 TTFT':>10}{'p95 TTFT':>10}{'load %':>8}{'run s':>7}")
    for name, (prefixes, zipf) in WORKLOADS.items():
        for policy in POLICIES:
            for gap in gaps if policy == "prefix-aware" else [Affinity.load_gap]:
                runs = []
                for seed in range(1, seeds + 1):
                    prompts = shared_prefix_prompts(sequence(prefixes, zipf, requests, seed), 3072, 192)
                    runs.append(simulate(policy, prompts, 64, concurrency, prefill_ms=prefill_ms, load_gap=gap))
                m = {k: sum(r[k] for r in runs) / len(runs) for k in runs[0]}
                label = f"{name} {policy}" + (f" gap={gap}" if len(gaps) > 1 and policy == "prefix-aware" else "")
                print(
                    f"{label:30}{m['hit'] * 100:7.1f}{m['req_s']:8.2f}"
                    f"{m['p50_ttft']:10.0f}{m['p95_ttft']:10.0f}{m['load'] * 100:8.1f}{m['seconds']:7.0f}"
                )


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("validate", help="compare the model with committed GPU runs")
    p = sub.add_parser("predict", help="the Week 3 workloads under each policy")
    p.add_argument("--prefill-ms", type=float, default=PREFILL_MS, help="per uncached prompt token")
    p.add_argument("--seeds", type=int, default=3)
    p.add_argument("--requests", type=int, default=1600)
    p.add_argument("--concurrency", type=int, default=32)
    p.add_argument("--load-gaps", type=int, nargs="+", default=[Affinity.load_gap])
    args = ap.parse_args()
    if args.command == "validate":
        validate()
    else:
        predict(args.prefill_ms, args.seeds, args.requests, args.concurrency, args.load_gaps)


if __name__ == "__main__":
    main()
