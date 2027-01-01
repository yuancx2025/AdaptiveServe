"""Predicts the Week 3 and Week 4 benchmarks. SIMULATED: no number here is a measurement.

    uv run python -m benchmarks.cache_sim validate   # against committed GPU runs
    uv run python -m benchmarks.cache_sim predict    # the Week 3 workloads, 32 closed-loop clients
    uv run python -m benchmarks.cache_sim predict --workloads P2 P3 P4 --rates 12 16 \
        --queue-weights 0.1 0.2 0.3 0.5 1.0       # Week 4: open-loop arrivals, an α sweep
    uv run python -m benchmarks.cache_sim indexes    # what the gateway's index settings change (kv-indexer.md)

The routing is real: every simulated request goes through gateway.router, so a
prediction also exercises the policy that will run. Each engine's cache is the
mock worker's. Only time is modelled, one engine step at a time, in the way
vLLM schedules: a step gives each running request one token, then fills its
token budget with waiting prompts while there are free sequence slots.

    step time = BASE + PER_SEQ x running requests + prefill cost x prompt tokens

The constants come from runs on one GPU: time per output token at concurrency 1
and 16, and the time the prefix cache saved per cached token.

Load is either closed-loop (a fixed number of clients, each sending its next
request when the last one ends, as in Week 3) or open-loop (requests arrive at
a fixed average rate whether or not the replicas keep up, as in Week 4). Open
loop draws Poisson arrivals from the seed, so every policy run with the same
seed gets the same prompts at the same times.

It cannot say how well the gateway's index matches vLLM's cache: here both
follow the same cache model. Only the GPU runs answer that. An index that
listens to cache events gets them as vLLM sends them: at the end of the engine
step that made the change, plus a small delay.
"""

from __future__ import annotations

import argparse
import csv
import heapq
import json
import math
import random
from collections import deque
from collections.abc import Callable, Set
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from statistics import mean, median

import httpx

from benchmarks.prefix_workload import sequence
from gateway.cacheview import CacheView
from gateway.cost import CostModel, Work
from gateway.observed import ObservedIndex
from gateway.proxy import Outcome, Rejected, RequestState, Selection, Worker
from gateway.registry import Registry
from gateway.router import POLICIES, USES_COST, Affinity, Router
from mockworker.prefix_cache import BYTES_PER_TOKEN, PrefixCache

BASE_MS = 15.7
PER_SEQ_MS = 0.087
PREFILL_MS = 0.051  # per uncached prompt token
CLIENT_MS = 3.0  # from the end of one request to the next one's arrival at the engine
STEP_TOKENS = 8192  # vLLM's default budget on this GPU
SLOTS = 16
CACHE_BLOCKS = 3000  # of 64 tokens, per replica
EVENT_MS = 1.0  # from the end of an engine step until the gateway has its cache events
BURST_MS = 5.0  # between the requests of one burst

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
    finished: float | None = None
    requested: int = 0  # output tokens asked for (output counts down to 0)
    reused: int = 0  # prompt tokens the engine had cached when it let the request in


class Engine:
    def __init__(self, cache_blocks: int, slots: int, prefill_ms: float, events: bool = False) -> None:
        self.cache = PrefixCache(cache_blocks, events=events)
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
            hits = self.cache.hit_tokens
            r.blocks, r.to_prefill = self.cache.admit(r.prompt)
            r.reused = self.cache.hit_tokens - hits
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
                    r.finished = now
                    done.append(r)
        for r in done:
            self.running.remove(r)
            self.cache.free(r.blocks or [])
        return done


def arrival_times(requests: int, rate: float, seed: int) -> list[float]:
    """When each request is sent, in ms: a Poisson process at `rate` requests
    per second. Like `vllm bench serve --request-rate R --burstiness 1`, the
    first request goes at 0 and each gap after it is exponential."""
    rng = random.Random(seed)
    times, now = [], 0.0
    for _ in range(requests):
        times.append(now)
        now += rng.expovariate(rate) * 1000
    return times


def burst_times(requests: int, rate: float, seed: int, burst: int) -> list[float]:
    """The same average rate, but `burst` requests at a time. A burst can begin
    before the one before it is over, so later requests can have earlier times."""
    starts = arrival_times(-(-requests // burst), rate / burst, seed)
    return [starts[i // burst] + BURST_MS * (i % burst) for i in range(requests)]


def simulate(
    policy: str,
    prompts: list[bytes],
    output: int | list[int],
    concurrency: int,
    workers: int = 2,
    cache_blocks: int = CACHE_BLOCKS,
    prefill_ms: float = PREFILL_MS,
    load_gap: int = Affinity.load_gap,
    *,
    rate: float | None = None,
    seed: int = 0,
    cost: CostModel | None = None,
    slo_ttft_ms: float = math.inf,
    slo_tpot_ms: float = math.inf,
    index: str = "none/lru",
    burst: int = 1,
    chat: Set[int] = frozenset(),
    restart_at: int | None = None,
    arrival_offsets_ms: list[float] | None = None,
    dispatch_probe: Callable[[Router, dict[str, Engine], int, float, bytes, int], Callable[[Selection], None]]
    | None = None,
    on_finished: Callable[[Request], None] | None = None,
    progress_model: str = "frozen",
    max_in_flight: int = 0,
    warmup_ms: float = 0.0,
) -> dict[str, float]:
    """One run. `output` is every request's output length, or a list with one
    per prompt; it goes in the body as max_tokens, as the benchmark sends it.
    With `rate` (requests per second), arrivals are open-loop and seeded by
    `seed`, and `concurrency` is ignored. `cost` is the gateway's cost model
    (it sizes everyone's work ledger; only cost-aware scores with it); its
    bytes per token is the simulated text's 4 unless given.

    `index` is the gateway's index setting, FEED/SPECULATION as --index-shadow
    spells it; lru has the engines' real size. Open-loop requests come `burst`
    at a time, each prompt at its own time, or at `arrival_offsets_ms` if given.
    The prompts numbered in `chat` are sent as chat messages, which the index
    cannot read. After `restart_at` requests were sent the gateway restarts:
    what it guessed is gone, and a feed replays everything.

    `max_in_flight` is the gateway's limit per worker (0 = none). A rejected
    request is gone: like the benchmark's, this client does not try again. It
    counts as a miss in `good_share`, and has no first token. The `_after`
    results cover the requests sent `warmup_ms` or more after the first."""
    if max_in_flight and rate is None:
        raise ValueError("a limit needs a rate: closed-loop clients would send their next request at once")
    if progress_model not in ("frozen", "early_prefill", "decode_decay", "both"):
        raise ValueError("unknown simulation-only progress model")
    if arrival_offsets_ms is not None and (
        rate is None
        or len(arrival_offsets_ms) != len(prompts)
        or any(not math.isfinite(t) or t < 0 for t in arrival_offsets_ms)
        or arrival_offsets_ms != sorted(arrival_offsets_ms)
    ):
        raise ValueError("explicit offsets require a rate and one finite, ordered nonnegative offset per prompt")
    outputs = [output] * len(prompts) if isinstance(output, int) else list(output)
    if len(outputs) != len(prompts) or min(outputs, default=1) < 1:
        raise ValueError("need one output length of at least 1 per prompt")
    ids = [f"w{i}" for i in range(workers)]
    registry = Registry([Worker(i, httpx.URL(f"http://{i}")) for i in ids])
    for i in ids:
        registry.record_probe(i, True, "simulated")
    capacity = max(cache_blocks, 1) * 64 * BYTES_PER_TOKEN
    cost = cost or CostModel(bytes_per_token=BYTES_PER_TOKEN)
    feed, _, speculation = index.partition("/")
    observed = ObservedIndex(ids, {b: bytes([b]) for b in range(256)}) if feed == "events" else None
    if observed is not None:
        for i in ids:
            observed.trust(i, True)

    def view() -> CacheView:
        return CacheView(ids, speculation, capacity, observed)

    affinity = Affinity(load_gap=load_gap)
    router = Router(registry, policy, view(), affinity, cost, max_in_flight=max_in_flight)
    engines = {i: Engine(cache_blocks, SLOTS, prefill_ms, events=observed is not None) for i in ids}

    # Events at the same time: arrivals (0) before steps start (1), so requests
    # sent together can share a step; steps end (2), freeing their slots,
    # before open-loop clients send (4), so a pick sees those releases. It also
    # sees the cache events that have arrived by then (3).
    events: list[tuple[float, int, int, str, Request | None]] = []
    if arrival_offsets_ms is not None:
        times = arrival_offsets_ms
    else:
        times = [0.0] * len(prompts) if rate is None else burst_times(len(prompts), rate, seed, burst)
    order = sorted(range(len(prompts)), key=times.__getitem__)
    pending, n = iter(enumerate(order)), 0  # the requests by number, as they are sent
    reported: dict[str, deque[list[dict]]] = {i: deque() for i in ids}
    rejected: list[float] = []  # when they were sent

    def push(at: float, kind: int, worker: str, request: Request | None = None) -> None:
        nonlocal n
        n += 1
        heapq.heappush(events, (at, kind, n, worker, request))

    def send(now: float) -> None:
        if (job := next(pending, None)) is None:
            return
        sent, number = job
        prompt, out = prompts[number], outputs[number]
        if sent == restart_at and observed is None:
            router.index = view()
        path, content = "/v1/completions", {"prompt": prompt.decode()}
        if number in chat:
            path, content = "/v1/chat/completions", {"messages": [{"role": "user", "content": prompt.decode()}]}
        observe = dispatch_probe(router, engines, number, now, prompt, out) if dispatch_probe else None
        selection = router.pick({"path": path}, json.dumps({**content, "max_tokens": out}).encode())
        assert selection is not None
        if isinstance(selection, Rejected):
            rejected.append(now)
            return
        if observe is not None:
            observe(selection)
        request = Request(selection.worker, prompt, now, out, selection=selection, requested=out)
        push(now + CLIENT_MS, 0, selection.worker.id, request)

    if rate is None:
        for _ in range(concurrency):
            send(0.0)
    else:
        for number in order:
            push(times[number], 4, "")
    finished: list[Request] = []
    now = 0.0
    while events:
        now, kind, _, wid, request = heapq.heappop(events)
        if kind == 4:
            send(now)
            continue
        if kind == 3:
            assert observed is not None
            _apply(observed, wid, reported[wid].popleft())
            continue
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
            done = engine.finish_step(now)
            if progress_model != "frozen":
                # Simulation only: the model knows actual token progress.
                # Adjust the same reservation carried by Selection; release()
                # frees its remainder exactly once. Never modify production state.
                state = next(s for s in registry.states if s.worker.id == wid)
                for r in engine.running:
                    assert r.selection is not None and r.selection.work is not None
                    old = r.selection.work
                    prefill = (
                        0
                        if r.first_token is not None and progress_model in ("early_prefill", "both")
                        else old.prefill_tokens
                    )
                    decode = r.output if progress_model in ("decode_decay", "both") else old.decode_tokens
                    if (prefill, decode) != (old.prefill_tokens, old.decode_tokens):
                        assert 0 <= prefill <= old.prefill_tokens and 0 <= decode <= old.decode_tokens
                        state.reserved_prefill_tokens -= old.prefill_tokens - prefill
                        state.reserved_decode_tokens -= old.decode_tokens - decode
                        assert state.reserved_prefill_tokens >= 0 and state.reserved_decode_tokens >= 0
                        r.selection = replace(r.selection, work=Work(prefill, decode))
            for r in done:
                finished.append(r)
                if on_finished is not None:
                    on_finished(r)
                rs = RequestState("", "POST", "", 0, worker=r.worker, outcome=Outcome.OK, selection=r.selection)
                router.release(rs)
                router.record(rs)
                if rate is None:
                    send(now)
            if changes := engine.cache.take_events():
                reported[wid].append(changes)
                push(now + EVENT_MS, 3, wid)
            engine.busy = bool(engine.running or engine.waiting)
            if engine.busy:
                push(now, 1, wid)
    leftover = [
        w.worker.id for w in registry.states if w.in_flight or w.reserved_prefill_tokens or w.reserved_decode_tokens
    ]
    assert not leftover, f"reserved work left at the end on {leftover}"

    ttfts = sorted(r.first_token - r.sent for r in finished if r.first_token is not None)
    # Time per output token after the first, as vllm bench computes it.
    tpots = {
        id(r): (r.finished - r.first_token) / (r.requested - 1)
        for r in finished
        if r.requested > 1 and r.finished is not None and r.first_token is not None
    }

    def is_good(r: Request) -> bool:
        assert r.first_token is not None
        return r.first_token - r.sent <= slo_ttft_ms and tpots.get(id(r), 0.0) <= slo_tpot_ms

    good = sum(map(is_good, finished))
    late = [r for r in finished if r.sent >= warmup_ms]
    ttfts_after = sorted(r.first_token - r.sent for r in late if r.first_token is not None)
    sent_after = len(late) + sum(at >= warmup_ms for at in rejected)
    prefixes = [w["prefix"] for w in router.snapshot()["workers"]]
    # What the index said when it picked, against what the engine then reused.
    # Chat requests are left out: the index has no opinion on them.
    errors = [
        abs((r.selection.prefix_matched_bytes or 0) // BYTES_PER_TOKEN - r.reused)
        for r in finished
        if r.selection is not None and r.selection.prompt_bytes
    ]
    queried = sum(e.cache.queried_tokens for e in engines.values())
    tpot_values = sorted(tpots.values())
    return {
        "hit": sum(e.cache.hit_tokens for e in engines.values()) / queried if queried else 0.0,
        "offered_req_s": rate or 0.0,
        "req_s": len(finished) / now * 1000,
        "tok_s": sum(r.requested for r in finished) / now * 1000,
        "p50_ttft": median(ttfts),
        "p95_ttft": ttfts[int(len(ttfts) * 0.95)],
        "p50_tpot": median(tpot_values) if tpot_values else 0.0,
        "goodput": good / now * 1000,
        "good_share": good / len(prompts),
        "load": sum(p["reasons"].get("load", 0) for p in prefixes) / len(prompts),
        "index_error": mean(errors) if errors else 0.0,
        "spill": sum(p["reasons"].get("spill", 0) for p in prefixes) / len(prompts),
        "rejected": len(rejected) / len(prompts),
        "rejected_after": 1 - len(late) / sent_after if sent_after else 0.0,
        "good_share_after": sum(map(is_good, late)) / sent_after if sent_after else 0.0,
        "p95_ttft_after": ttfts_after[int(len(ttfts_after) * 0.95)] if ttfts_after else 0.0,
        "seconds": now / 1000,
    }


def _apply(index: ObservedIndex, worker_id: str, events: list[dict]) -> None:
    """The mock cache's events (mockworker.prefix_cache), without the trip
    through msgpack that gateway.kvevents makes."""
    for e in events:
        if e["type"] == "BlockStored":
            index.store(worker_id, e["block_hashes"], e["parent_block_hash"], e["token_ids"], e["block_size"])
        elif e["type"] == "BlockRemoved":
            index.remove(worker_id, e["block_hashes"])
        else:
            index.clear(worker_id)


def text(kind: str, number: int, tokens: int) -> bytes:
    """Unique text of a given length in the mock cache's 4-byte tokens."""
    unit = f"{kind}{number:07d}".encode()
    return (unit * (tokens * BYTES_PER_TOKEN // len(unit) + 1))[: tokens * BYTES_PER_TOKEN]


def shared_prefix_prompts(order: list[int], prefix_len: int, suffix_len: int) -> list[bytes]:
    return [text("p", p, prefix_len) + text("s", i, suffix_len) for i, p in enumerate(order)]


def mixed_length_jobs(
    requests: int, seed: int, input_len: int = 2048, output_len: int = 256, range_ratio: float = 0.75
) -> tuple[list[bytes], list[int]]:
    """P4: no two prompts share a beginning, and lengths vary. Each input and
    output length is drawn uniformly from len × (1 ± range_ratio), as vLLM's
    random dataset does with --random-range-ratio (to be confirmed on the
    cluster, plan item PRE-1): 512–3,584 tokens in, 64–448 out by default."""
    rng = random.Random(seed)

    def draw(length: int) -> int:
        return rng.randint(max(1, int(length * (1 - range_ratio))), int(length * (1 + range_ratio)))

    lengths = [(draw(input_len), draw(output_len)) for _ in range(requests)]
    return [text("u", i, n) for i, (n, _) in enumerate(lengths)], [out for _, out in lengths]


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


WORKLOADS = {"P1": (20, 0.0), "P2": (80, 0.0), "P3": (80, 1.1)}  # prefixes, zipf; P4 is mixed_length_jobs


def workload(name: str, requests: int, seed: int) -> tuple[list[bytes], list[int]]:
    """The prompts and output lengths of one benchmark round."""
    if name == "P4":
        return mixed_length_jobs(requests, seed)
    prefixes, zipf = WORKLOADS[name]
    return shared_prefix_prompts(sequence(prefixes, zipf, requests, seed), 3072, 192), [64] * requests


@dataclass(frozen=True)
class Scenario:
    """Traffic that can tell the gateway's index settings apart."""

    rate: float
    prefixes: int | None = None  # None: every burst has a new one
    zipf: float = 0.0
    burst: int = 1
    chat_share: float = 0.0
    restart: bool = False  # of the gateway, halfway


SCENARIOS = {
    "P2": Scenario(13, *WORKLOADS["P2"]),
    "P3": Scenario(13, *WORKLOADS["P3"]),
    "B8": Scenario(10, burst=8),
    "P2-restart": Scenario(10, *WORKLOADS["P2"], restart=True),
    "U30": Scenario(10, prefixes=50, chat_share=0.3),
}
INDEXES = ("none/none", "none/in-flight", "none/lru", "events/none", "events/in-flight")
REPORTED = ("hit", "p50_ttft", "p95_ttft", "good_share", "index_error")


def simulate_index(name: str, index: str, seed: int, requests: int) -> dict[str, float]:
    """One round of a scenario with Week 4's cost-aware settings."""
    s = SCENARIOS[name]
    if s.prefixes is None:
        order = [seed * 100_000 + i // s.burst for i in range(requests)]
    else:
        order = sequence(s.prefixes, s.zipf, requests, seed)
    rng = random.Random(f"chat {seed}")
    chat = {i for i in range(requests) if rng.random() < s.chat_share}
    prompts = [
        text("chat", i, 3264) if i in chat else p for i, p in enumerate(shared_prefix_prompts(order, 3072, 192))
    ]
    cost = CostModel(bytes_per_token=BYTES_PER_TOKEN, queue_weight=0.1)
    return simulate(
        "cost-aware",
        prompts,
        64,
        0,
        prefill_ms=0.07256,
        rate=s.rate,
        seed=seed,
        cost=cost,
        slo_ttft_ms=1000,
        slo_tpot_ms=40,
        index=index,
        burst=s.burst,
        chat=chat,
        restart_at=requests // 2 if s.restart else None,
    )


def compare_indexes(names: list[str], seeds: int, requests: int) -> dict[tuple[str, str], dict[str, float]]:
    """Every scenario with every index setting, the mean over the seeds. Within
    a seed all settings get the same requests at the same times."""
    jobs = [(name, index, seed, requests) for name in names for index in INDEXES for seed in range(1, seeds + 1)]
    with ProcessPoolExecutor() as pool:
        runs = dict(zip(jobs, pool.map(simulate_index, *zip(*jobs, strict=True)), strict=True))
    table = {}
    print(f"SIMULATED, cost-aware with a queue weight of 0.1, {requests} requests, mean of {seeds} seeds")
    for name in names:
        s = SCENARIOS[name]
        title = f"{name} at {s.rate:g} req/s"
        print(f"\n{title:32}{'hit %':>7}{'p50 TTFT':>10}{'p95 TTFT':>10}{'good %':>8}{'error':>7}")
        for index in INDEXES:
            m = {k: mean(runs[name, index, seed, requests][k] for seed in range(1, seeds + 1)) for k in REPORTED}
            table[name, index] = m
            print(
                f"  {index:30}{m['hit'] * 100:7.1f}{m['p50_ttft']:10.0f}{m['p95_ttft']:10.0f}"
                f"{m['good_share'] * 100:8.1f}{m['index_error']:7.0f}"
            )
    print("\nerror: tokens between what the index said and what the engine reused, for prompts it can read")
    return table


COLUMNS = [
    "hit",
    "offered_req_s",
    "req_s",
    "p50_ttft",
    "p95_ttft",
    "p50_tpot",
    "goodput",
    "good_share",
    "load",
    "seconds",
]


def predict(
    workloads: list[str],
    policies: list[str],
    rates: list[float],
    concurrency: int,
    queue_weights: list[float],
    gaps: list[int],
    seeds: int,
    requests: int,
    prefill_ms: float,
    cost: CostModel,
    slo_ttft_ms: float,
    slo_tpot_ms: float,
    csv_path: Path | None = None,
) -> list[dict]:
    """Every workload × load × policy (× load gap for prefix-aware, × queue
    weight for cost-aware), averaged over seeds 1..seeds. Within a seed every
    policy gets the same prompts, output lengths and arrival times."""
    loads: list[float | None] = list(rates) or [None]
    print(
        f"SIMULATED, {prefill_ms} ms per uncached prompt token, "
        + (f"open loop at {', '.join(f'{r:g}' for r in rates)} req/s" if rates else f"{concurrency} clients")
        + f", mean of {seeds} seeds, SLO TTFT <= {slo_ttft_ms:g} ms and TPOT <= {slo_tpot_ms:g} ms"
    )
    print(
        f"{'':34}{'hit %':>7}{'offered':>8}{'req/s':>8}{'p50 TTFT':>10}{'p95 TTFT':>10}"
        f"{'p50 TPOT':>10}{'goodput':>9}{'good %':>8}{'load %':>8}{'run s':>7}"
    )
    rows = []
    for name in workloads:
        rounds = [workload(name, requests, seed) for seed in range(1, seeds + 1)]
        for rate in loads:
            for policy in policies:
                variants: list[tuple[int, float]] = [(Affinity.load_gap, cost.queue_weight)]
                if policy == "prefix-aware":
                    variants = [(g, cost.queue_weight) for g in gaps]
                elif policy in USES_COST:
                    variants = [(Affinity.load_gap, a) for a in queue_weights]
                for gap, alpha in variants:
                    model = CostModel(
                        prefill_ms_per_token=cost.prefill_ms_per_token,
                        decode_ms_per_token=cost.decode_ms_per_token,
                        queue_weight=alpha,
                        bytes_per_token=cost.bytes_per_token,
                        default_output_tokens=cost.default_output_tokens,
                    )
                    runs = [
                        simulate(
                            policy,
                            prompts,
                            outputs,
                            concurrency,
                            prefill_ms=prefill_ms,
                            load_gap=gap,
                            rate=rate,
                            seed=seed,
                            cost=model,
                            slo_ttft_ms=slo_ttft_ms,
                            slo_tpot_ms=slo_tpot_ms,
                        )
                        for seed, (prompts, outputs) in enumerate(rounds, start=1)
                    ]
                    m = {k: mean(r[k] for r in runs) for k in COLUMNS}
                    label = f"{name} {policy}"
                    if policy == "prefix-aware" and len(gaps) > 1:
                        label += f" gap={gap}"
                    if policy in USES_COST:
                        label += f" a={alpha:g}"
                    offered = f"{rate:8g}" if rate else f"{'-':>8}"
                    print(
                        f"{label:34}{m['hit'] * 100:7.1f}{offered}{m['req_s']:8.2f}"
                        f"{m['p50_ttft']:10.0f}{m['p95_ttft']:10.0f}{m['p50_tpot']:10.1f}"
                        f"{m['goodput']:9.2f}{m['good_share'] * 100:8.1f}{m['load'] * 100:8.1f}{m['seconds']:7.0f}"
                    )
                    rows.append(
                        {
                            "workload": name,
                            "traffic": f"rate{rate:g}" if rate else f"c{concurrency}",
                            "policy": policy,
                            "load_gap": gap if policy == "prefix-aware" else "",
                            "queue_weight": alpha if policy in USES_COST else "",
                            "seeds": seeds,
                            **{k: round(v, 4) for k, v in m.items()},
                        }
                    )
    if csv_path is not None:
        with csv_path.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("validate", help="compare the model with committed GPU runs")
    p = sub.add_parser("predict", help="each workload under each policy")
    p.add_argument("--workloads", nargs="+", choices=[*WORKLOADS, "P4"], default=list(WORKLOADS))
    p.add_argument("--policies", nargs="+", choices=list(POLICIES), default=list(POLICIES))
    p.add_argument("--rates", type=float, nargs="+", default=[], help="open loop at these req/s (default: closed loop)")
    p.add_argument("--concurrency", type=int, default=32, help="closed-loop clients, without --rates")
    p.add_argument("--prefill-ms", type=float, default=PREFILL_MS, help="the engines' cost per uncached prompt token")
    p.add_argument("--seeds", type=int, default=3)
    p.add_argument("--requests", type=int, default=1600)
    p.add_argument("--load-gaps", type=int, nargs="+", default=[Affinity.load_gap], help="prefix-aware")
    default = CostModel()
    p.add_argument(
        "--queue-weights", type=float, nargs="+", default=[default.queue_weight], help="cost-aware: the α values"
    )
    p.add_argument(
        "--cost-prefill-ms",
        type=float,
        default=default.prefill_ms_per_token,
        help="the gateway's estimate per uncached prompt token, as passed with --cost-prefill-ms-per-token",
    )
    p.add_argument("--cost-decode-ms", type=float, default=default.decode_ms_per_token)
    p.add_argument("--slo-ttft-ms", type=float, default=1000.0, help="goodput: first token within this")
    p.add_argument("--slo-tpot-ms", type=float, default=40.0, help="goodput: and each later token within this")
    p.add_argument("--csv", type=Path, help="also write the table here")
    x = sub.add_parser("indexes", help="each index setting on traffic that can tell them apart")
    x.add_argument("--scenarios", nargs="+", choices=list(SCENARIOS), default=list(SCENARIOS))
    x.add_argument("--seeds", type=int, default=10)
    x.add_argument("--requests", type=int, default=800)
    args = ap.parse_args()
    if args.command == "validate":
        validate()
        return
    if args.command == "indexes":
        compare_indexes(args.scenarios, args.seeds, args.requests)
        return
    cost = CostModel(
        prefill_ms_per_token=args.cost_prefill_ms,
        decode_ms_per_token=args.cost_decode_ms,
        bytes_per_token=BYTES_PER_TOKEN,  # the simulated text's, not a real tokenizer's
    )
    predict(
        args.workloads,
        args.policies,
        args.rates,
        args.concurrency,
        args.queue_weights,
        args.load_gaps,
        args.seeds,
        args.requests,
        args.prefill_ms,
        cost,
        args.slo_ttft_ms,
        args.slo_tpot_ms,
        args.csv,
    )


if __name__ == "__main__":
    main()
