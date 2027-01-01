"""Scores the gateway's cache index against what vLLM reused, from recorded runs
(step IX-1 of docs/plans/kv-indexer.md).

    # Find V0's capacity on a sizing run, then freeze it:
    python -m benchmarks.index_replay size runs/sizing --cache-blocks 3000
    # Score other runs with it:
    python -m benchmarks.index_replay score runs/p2-r1 runs/p2-r2 runs/b8-r1 \\
        --tokenizer tokenizer.json --cache-blocks 3000 --v0-bytes 1300000 \\
        --label "real vLLM 0.34.0 cache, CPU timing" --csv scores.csv > scores.md

A run is a folder with workload.jsonl, trace.jsonl, frames.jsonl and
gateway.log (one file, also if the gateway was restarted). It is replayed in
time order: event batches when they were received, picks when the gateway
routed, releases when it freed the slot. Every request goes to the worker that
served it in the run. At each pick, every version says how many leading bytes of
the prompt that worker has, knowing only what had arrived by then. That is
compared with the cached_tokens of the request. All answers come from the
gateway's own classes.

From bytes to tokens. V0's bytes are divided by the run's measured bytes per
token. The others count the tokens of the prompt that end within those bytes,
with the real tokenizer. The live gateway has no tokenizer and would divide too,
so "V0 by tokenizer" and "V3 by average" swap the two methods: they show how
much of a difference is the conversion and not the index. Then vLLM's rule is
applied: whole blocks, and never the last prompt token.

"V2 at lookup" checks the matcher, not the timing, and the plan's 99% target is
about this row. An engine looks a prompt up, evicts and then stores, so right
before a request's own blocks are stored, V2 has what the lookup saw. The text
of the blocks says whose they are, never the matcher, or a broken one could hide
its own mistakes. A request without blocks of its own in the feed cannot be
placed and is not in this row. The report counts those.

Assumed, because the files cannot show it:
  - A restarted gateway gets the whole feed back at once (vLLM's replay buffer
    still has every batch). It forgets everything else.
  - From the moment the gateway marks a worker down until that worker's next
    batch, the feed gives it no credit. The live listener would ask it.

Prompts, token IDs and block hashes never appear in any output. Needs msgspec
(the `events` group) and, to score, the tokenizers package: the vLLM environment
has both.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import sys
from array import array
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from itertools import accumulate
from pathlib import Path
from statistics import mean
from typing import Any, NamedTuple

import httpx

from gateway.cacheview import CacheView
from gateway.cost import CostModel, Work
from gateway.kvevents import Frame, apply_batch, read_frames
from gateway.kvindex import BLOCK_BYTES, Prompt, read_prompt
from gateway.observed import EngineHash, ObservedIndex, load_token_bytes
from gateway.proxy import Worker
from gateway.registry import Health, Registry
from gateway.router import Candidate, cost_aware

Views = dict[str, CacheView]

BLOCK_SIZE = 64  # tokens per engine block, in every setup of the plan
RECOVERY = 60.0  # seconds after a restart that are reported apart
SHARES = [n / 20 for n in range(6, 31)]  # the capacities to try for V0, as shares of the engine's cache
PATHS = {"text": "/v1/completions", "chat": "/v1/chat/completions"}

AS_RUN = "as run"  # V0 with the capacity the recorded gateway had, to check the replay itself
AT_LOOKUP = "V2 at lookup"
# name of the row, whose answer it uses, whether the tokenizer converts it
VERSIONS = (
    ("V0", "V0", False),
    ("V0 tokens x4", "V0 tokens x4", False),
    ("V1", "V1", True),
    ("V2", "V2", True),
    ("V3", "V3", True),
    ("V0 by tokenizer", "V0", True),
    ("V3 by average", "V3", False),
    (AT_LOOKUP, AT_LOOKUP, True),
)
SLICES = ("all", "burst", "gateway restart", "engine restart")


@dataclass(slots=True)
class Request:
    id: str
    kind: str  # "text", "chat", or "unknown" when only the gateway's log has it
    group: str | None = None
    prompt: Prompt = field(default_factory=Prompt, repr=False)  # with its text; empty unless kind is "text"
    # With a tokenizer only: where each token ends, in bytes, and V1's keys.
    ends: list[int] = field(default_factory=list, repr=False)
    token_blocks: Prompt = field(default_factory=Prompt, repr=False)
    worker: str | None = None  # who served it; None if the gateway never sent it anywhere
    routed_at: float = 0.0
    released_at: float = 0.0
    logged_match: int = 0  # what the recorded gateway thought was cached, in bytes
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    # Set by the replay.
    slices: set[str] = field(default_factory=lambda: {"all"})
    matched: dict[str, int] = field(default_factory=dict)  # version -> leading bytes its worker has
    choice: dict[str, str] = field(default_factory=dict)  # version -> the worker it would have picked
    released: bool = False
    last_stored: EngineHash | None = None  # the last block of its own in the feed

    @property
    def scored(self) -> bool:
        return self.worker is not None and self.prompt_tokens is not None and self.cached_tokens is not None

    @property
    def had_to_store(self) -> bool:
        """The engine computed at least one whole block of it."""
        return self.scored and self.cached_tokens < self.prompt_tokens // BLOCK_SIZE * BLOCK_SIZE


@dataclass
class Run:
    name: str
    requests: list[Request]
    workers: list[str]  # in the order the gateway was given them
    starts: list[float]  # of the gateway; all but the first are restarts
    health: list[tuple[float, str, Health]]
    cost: CostModel
    index_bytes: int | None  # V0's capacity in the recorded gateway
    token_bytes: Mapping[int, bytes] = field(default_factory=dict, repr=False)
    frames: list[tuple[Frame, bool]] = field(default_factory=list)  # and whether it opens a new engine process
    engine_restarts: list[tuple[str, float, float]] = field(default_factory=list)  # worker, last old batch, first new
    feed_complete: bool = True
    notes: list[str] = field(default_factory=list)

    @property
    def text(self) -> list[Request]:
        return [r for r in self.requests if r.kind == "text"]

    @property
    def bytes_per_token(self) -> float:
        scored = [r for r in self.text if r.scored]
        if not scored:
            raise ValueError(f"run {self.name}: no text request has usage, so there is nothing to score")
        return sum(r.prompt.size for r in scored) / sum(r.prompt_tokens for r in scored)


# --- Reading a run


class Tokens(NamedTuple):
    table: Mapping[int, bytes]  # the bytes each token ID stands for
    encode: Callable[[str], Sequence[int]]


def load_tokens(path: Path) -> Tokens:
    try:
        from tokenizers import Tokenizer
    except ImportError:
        raise ValueError("scoring needs the tokenizers package: use the vLLM environment's Python") from None
    table, tokenizer = load_token_bytes(path), Tokenizer.from_file(str(path))
    return Tokens(table, lambda text: tokenizer.encode(text).ids)


def read_rows(path: Path) -> list[dict[str, Any]]:
    with path.open() as f:
        return [json.loads(line) for line in f if line.strip()]


def read_log(path: Path) -> list[dict[str, Any]]:
    rows = []
    with path.open(errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue  # it is the gateway's stderr, which can hold more than its log
            if isinstance(row, dict) and "msg" in row:
                rows.append(row)
    return rows


def token_block_keys(ids: Sequence[int], size: int) -> Prompt:
    """The prompt as V1 sees it: read_prompt()'s chained keys, over blocks of tokens."""
    keys, key = [], b""
    for end in range(BLOCK_SIZE, len(ids) + 1, BLOCK_SIZE):
        key = hashlib.blake2b(key + array("I", ids[end - BLOCK_SIZE : end]).tobytes(), digest_size=16).digest()
        keys.append(key)
    return Prompt(size, tuple(keys))


def load_run(name: str, folder: Path, tokens: Tokens | None = None) -> Run:
    """Without tokens the event frames are not read, which is enough for V0."""
    log = read_log(folder / "gateway.log")
    started = [row for row in log if row["msg"] == "listening"]
    if not started:
        raise ValueError(f"run {name}: the gateway's log does not begin with its start")
    check_recording(name, log)
    config = started[0]
    trace = {row["id"]: row for row in read_rows(folder / "trace.jsonl")}
    routed: dict[str, dict[str, Any]] = {}
    for row in log:
        if row["msg"] != "request finished" or row.get("worker") is None:
            continue
        if row.get("routed_at") is None or row.get("released_at") is None:
            raise ValueError(f"run {name}: the gateway's log has no routed_at or released_at")
        if row["request_id"] in routed:
            raise ValueError(f"run {name}: request {row['request_id']} is in the gateway's log twice")
        routed[row["request_id"]] = row

    requests, retokenized = [], 0
    for row in read_rows(folder / "workload.jsonl"):
        kind = row["kind"]
        payload = {"messages": row["messages"]} if kind == "chat" else {"prompt": row["prompt"]}
        body = json.dumps(payload | {"max_tokens": row.get("max_tokens")}).encode()
        r = Request(row["id"], kind, row.get("group"), read_prompt(PATHS[kind], body, text=True))
        if (seen := trace.get(r.id)) is not None:
            r.prompt_tokens, r.cached_tokens = seen["prompt_tokens"], seen["cached_tokens"]
        if kind == "text" and tokens is not None:
            ids = tokens.encode(row["prompt"])
            r.ends = list(accumulate(len(tokens.table.get(i, b"")) for i in ids))
            r.token_blocks = token_block_keys(ids, r.prompt.size)
            retokenized += r.prompt_tokens is not None and r.prompt_tokens != len(ids)
        requests.append(r)
    known = {r.id for r in requests}
    strangers = [Request(i, "unknown") for i in routed if i not in known]
    requests += strangers

    for r in requests:
        if (row := routed.get(r.id)) is None:
            continue
        r.worker, r.routed_at = row["worker"], row["routed_at"]
        # A release always follows its own pick, however coarse the clock.
        r.released_at = max(row["released_at"], math.nextafter(r.routed_at, math.inf))
        r.logged_match = row.get("prefix_matched_bytes") or 0
        if (served_by := trace.get(r.id, {}).get("worker")) not in (None, r.worker):
            raise ValueError(f"run {name}: request {r.id} went to {r.worker} in the log and {served_by} in the trace")
        if r.kind == "text" and row.get("prompt_bytes") not in (None, r.prompt.size):
            raise ValueError(f"run {name}: request {r.id} had another prompt, so the workload is of another run")

    run = Run(
        name,
        requests,
        workers=list(config.get("workers") or {}),
        starts=[_unix(row) for row in started],
        health=[
            (row.get("changed_at") or _unix(row), row["worker"], Health(row["to"]))
            for row in log
            if row["msg"] == "worker health changed"
        ],
        cost=CostModel(**(config.get("cost") or config.get("work_estimate") or {})),
        index_bytes=config.get("prefix_index_bytes"),
    )
    if tokens is not None:
        run.token_bytes = tokens.table
        _read_feed(run, folder / "frames.jsonl")
    named = {r.worker for r in requests if r.worker} | {f.worker for f, _ in run.frames} | {w for _, w, _ in run.health}
    if strange := named - set(run.workers):
        raise ValueError(f"run {name}: the gateway was not started with a worker {', '.join(sorted(strange))}")
    if strangers:
        run.notes.append(
            f"{len(strangers)} requests are only in the gateway's log. Their prompts are unknown, so the replay has"
            " no trace of them but their slot."
        )
    if retokenized:
        run.notes.append(f"The tokenizer and the engine disagree on the length of {retokenized} prompts.")
    if "cost" not in config:
        run.notes.append("The run was not routed by cost-aware: routing decisions use its default coefficients.")
    return run


def _unix(row: dict[str, Any]) -> float:
    return datetime.fromisoformat(row["time"]).timestamp()


def check_recording(name: str, log: list[dict[str, Any]]) -> None:
    """Refuses a run in which a request could have had a second worker or
    none. What an index would have chosen is then not comparable with what the
    gateway did."""
    for row in log:
        if row["msg"] == "listening" and "admission" in row:
            raise ValueError(f"run {name}: the gateway had a request limit, so record without --max-in-flight")
        if row["msg"] == "request finished" and row.get("first_worker") is not None:
            raise ValueError(f"run {name}: request {row['request_id']} was retried, so record with --retries 0")


def _read_feed(run: Run, path: Path) -> None:
    last: dict[str, tuple[int, float]] = {}  # worker -> number and time of its last batch
    lost: Counter[str] = Counter()
    for frame in read_frames(path):
        seq, before = last.get(frame.worker, (-1, -math.inf))
        # Batches are in the order to apply them. One that came live while the
        # recorder waited for older ones could only be applied after those.
        frame = replace(frame, received_at=max(frame.received_at, before))
        restarted = frame.seq <= seq
        if restarted:
            run.engine_restarts.append((frame.worker, before, frame.received_at))
        lost[frame.worker] += frame.seq - (0 if restarted else seq + 1)
        last[frame.worker] = (frame.seq, frame.received_at)
        run.frames.append((frame, restarted))
    for worker in run.workers:
        _, end = last.get(worker, (-1, -math.inf))
        # Nor did anything say what was stored between the last batch we have of
        # an old engine process and the first one of the next.
        silent = [(end, math.inf), *((old, new) for w, old, new in run.engine_restarts if w == worker)]
        after = sum(
            r.worker == worker and r.had_to_store and any(a < r.routed_at and r.released_at < b for a, b in silent)
            for r in run.requests
        )
        if lost[worker] or after:
            run.feed_complete = False
            run.notes.append(
                f"INCOMPLETE FEED: worker {worker} has {lost[worker]} numbers missing between its batches, and {after}"
                " requests that stored blocks came after the last one of a process. The rows with a feed are not valid."
            )


# --- Replaying it

# At the same instant: what the pick could know comes before it, and a batch
# that arrived with it comes after.
START, HEALTH, RELEASE, PICK, BATCH = range(5)


class Feed(ObservedIndex):
    """What the engines reported. It also notes V2's answer for each request at
    the moment its engine looked it up: right before its own blocks are stored."""

    def __init__(self, run: Run) -> None:
        super().__init__(run.workers, run.token_bytes)
        self.token_bytes = run.token_bytes
        self.texts: dict[EngineHash | None, bytes] = {None: b""}  # of each block, with everything before it
        self.depths: dict[EngineHash | None, int] = {None: 0}  # the tokens up to the end of each block
        self.open: dict[str, list[Request]] = {w: [] for w in run.workers}  # in the order they were sent

    def store(
        self,
        worker_id: str,
        hashes: Sequence[EngineHash],
        parent: EngineHash | None,
        token_ids: Sequence[int],
        block_size: int,
    ) -> None:
        if block_size != BLOCK_SIZE:
            raise ValueError(f"worker {worker_id} has blocks of {block_size} tokens, not {BLOCK_SIZE}")
        text = self.texts.get(parent)
        if text is not None:
            for n, block in enumerate(hashes):
                tokens = token_ids[n * BLOCK_SIZE : (n + 1) * BLOCK_SIZE]
                text += b"".join(self.token_bytes.get(t, b"") for t in tokens)
                self.texts[block] = text
                self.depths[block] = self.depths[parent] + (n + 1) * BLOCK_SIZE
            self._looked_up(worker_id, text, parent, hashes[-1])
        super().store(worker_id, hashes, parent, token_ids, block_size)

    def _looked_up(self, worker_id: str, text: bytes, parent: EngineHash | None, last: EngineHash) -> None:
        """Finds whose blocks these are: the first request, since engines admit
        in order, whose prompt begins with all of their text. A long prompt is
        stored in parts, so one that was looked up before is only a match for
        blocks that go on where its own ended. The first blocks of any other
        begin right after what the engine reused for it. That rules out blocks
        of a request that vLLM computes a second time after a preemption, or of
        one that waits behind a cancelled request."""
        for r in self.open[worker_id]:
            first = r.last_stored is None
            if first and r.cached_tokens not in (None, self.depths[parent]):
                continue
            if (first or r.last_stored == parent) and r.prompt.text.startswith(text):
                if first:
                    r.matched[AT_LOOKUP] = self.match(worker_id, r.prompt)
                r.last_stored = last
                return

    def forget_released(self, worker_id: str) -> None:
        self.open[worker_id] = [r for r in self.open[worker_id] if not r.released]


class Gateway:
    """What one gateway process keeps, and loses when it restarts."""

    def __init__(self, run: Run, views: Views) -> None:
        self.views = views
        self.registry = Registry([Worker(w, httpx.URL(f"http://worker-{n}")) for n, w in enumerate(run.workers)])
        self.states = {s.worker.id: s for s in self.registry.states}
        probed = {worker for _, worker, _ in run.health}
        for worker, state in self.states.items():
            state.health = Health.UNKNOWN if worker in probed else Health.UP
        self.last = -1  # index of the last worker picked

    def rotated_up(self) -> list[Any]:
        """The candidates in the order Router.pick() offers them."""
        states = self.registry.states
        return [s for i in range(len(states)) if (s := states[(self.last + 1 + i) % len(states)]).health is Health.UP]


class Replay:
    def __init__(self, run: Run, make_views: Callable[[ObservedIndex], Views]) -> None:
        self.run, self.make_views = run, make_views
        self.feed = Feed(run)
        for worker in run.workers:
            self.feed.trust(worker, True)
        self.running: Counter[str | None] = Counter()  # requests outstanding, by group
        self.reserved: dict[str, tuple[Gateway, Work, int]] = {}
        self.start()

    def play(self) -> None:
        events: list[tuple[float, int, int, Callable[[], None]]] = []

        def at(when: float, kind: int, do: Callable[[], None]) -> None:
            events.append((when, kind, len(events), do))

        for when in self.run.starts[1:]:
            at(when, START, self.start)
        for when, worker, health in self.run.health:
            at(when, HEALTH, lambda w=worker, h=health: self.set_health(w, h))
        for frame, restarted in self.run.frames:
            at(frame.received_at, BATCH, lambda f=frame, r=restarted: self.receive(f, r))
        for r in sorted((r for r in self.run.requests if r.worker is not None), key=lambda r: r.routed_at):
            at(r.routed_at, PICK, lambda r=r: self.pick(r))
            at(r.released_at, RELEASE, lambda r=r: self.release(r))
        for *_, do in sorted(events, key=lambda e: e[:3]):
            do()

    def start(self) -> None:
        self.gateway = Gateway(self.run, self.make_views(self.feed))

    def set_health(self, worker: str, health: Health) -> None:
        state = self.gateway.states[worker]
        state.health = health
        state.transitions += 1  # V0 drops what it knew about the worker
        if health is Health.DOWN:
            self.feed.trust(worker, False)

    def receive(self, frame: Frame, restarted: bool) -> None:
        worker = frame.worker
        if restarted:
            self.feed.restarted(worker)
            self.feed.forget_released(worker)  # they were the old process's
        self.feed.trust(worker, True)
        apply_batch(self.feed, worker, frame.payload)
        # Only now: a response can end before the batch of its step arrives.
        self.feed.forget_released(worker)

    def pick(self, r: Request) -> None:
        gw, up = self.gateway, self.gateway.rotated_up()
        assert r.worker is not None
        self._slice(r)
        for name, view in gw.views.items():
            prompt = _as_seen_by(name, r)
            matched = {w: view.match(w, s.transitions, prompt) for w, s in gw.states.items()}
            if name == "V1":
                # The index counts BLOCK_BYTES per key. Here a key stands for a block of tokens.
                matched = {w: r.ends[n // BLOCK_BYTES * BLOCK_SIZE - 1] if n else 0 for w, n in matched.items()}
            r.matched[name] = matched[r.worker]
            if up:
                candidates = [Candidate(s, matched[s.worker.id]) for s in up]
                r.choice[name] = cost_aware(candidates, r.prompt, self.run.cost)[0].state.worker.id
            view.record(r.worker, prompt, matched[r.worker])
        # The queue is the same for every version: the work the recorded
        # gateway reserved, from the match it had.
        work = self.run.cost.estimate(r.prompt, r.logged_match)
        state = gw.states[r.worker]
        gw.registry.reserve(state, work)
        gw.last = gw.registry.states.index(state)
        self.reserved[r.id] = (gw, work, self.feed.generation(r.worker))
        self.feed.open[r.worker].append(r)

    def _slice(self, r: Request) -> None:
        if r.group is not None and self.running[r.group]:
            r.slices.add("burst")
        self.running[r.group] += 1
        if any(start <= r.routed_at < start + RECOVERY for start in self.run.starts[1:]):
            r.slices.add("gateway restart")
        for worker, last_old, first_new in self.run.engine_restarts:
            if worker == r.worker and last_old <= r.routed_at < first_new + RECOVERY:
                r.slices.add("engine restart")

    def release(self, r: Request) -> None:
        assert r.worker is not None
        self.running[r.group] -= 1
        gw, work, generation = self.reserved.pop(r.id)
        gw.registry.release(r.worker, work)
        for name, view in gw.views.items():
            view.release(r.worker, _as_seen_by(name, r), generation)
        r.released = True


def _as_seen_by(version: str, r: Request) -> Prompt:
    return r.token_blocks if version == "V1" else r.prompt


# --- Scoring it


class Errors(NamedTuple):
    """Predicted minus reused tokens, over some requests. All NaN if there are none."""

    mean_abs_error: float = math.nan
    bias: float = math.nan
    p95_over: float = math.nan  # 95th percentile (nearest rank) of the overprediction, which can be 0
    over_by_more_than_a_block: float = math.nan  # this and the next are shares
    exact: float = math.nan


@dataclass(frozen=True)
class Row:
    run: str
    slice: str
    version: str
    feed_complete: bool
    requests: int  # text requests in the slice
    scored: int
    picks: int | None  # text requests routed; None where a version only converts or checks
    other_than_v0: int | None  # picks where cost-aware would choose another worker than with V0
    errors: Errors


def measure(requests: Iterable[Request], source: str, bytes_per_token: float | None) -> tuple[int, Errors]:
    """How many requests `source` can be scored on, and its errors. Without
    bytes_per_token the prompt's own tokens are counted."""
    found = []
    for r in requests:
        if not r.scored or (matched := r.matched.get(source)) is None:
            continue
        tokens = bisect_right(r.ends, matched) if bytes_per_token is None else int(matched / bytes_per_token)
        found.append(min(tokens, r.prompt_tokens - 1) // BLOCK_SIZE * BLOCK_SIZE - r.cached_tokens)
    if not found:
        return 0, Errors()
    n, over = len(found), sorted(max(e, 0) for e in found)
    return n, Errors(
        mean(abs(e) for e in found),
        mean(found),
        over[math.ceil(0.95 * n) - 1],
        sum(e > BLOCK_SIZE for e in found) / n,
        found.count(0) / n,
    )


def score(run: Run, cache_blocks: int, v0_bytes: int) -> list[Row]:
    def views(feed: ObservedIndex) -> Views:
        made = {
            "V0": CacheView(run.workers, "lru", v0_bytes),
            "V0 tokens x4": CacheView(run.workers, "lru", cache_blocks * BLOCK_SIZE * 4),
            "V1": CacheView(run.workers, "lru", cache_blocks * BLOCK_BYTES),
            "V2": CacheView(run.workers, "none", feed=feed),
            "V3": CacheView(run.workers, "in-flight", feed=feed),
        }
        if run.index_bytes:
            made[AS_RUN] = CacheView(run.workers, "lru", run.index_bytes)
        return made

    average = run.bytes_per_token
    Replay(run, views).play()
    scored = [r for r in run.text if r.scored]
    unplaced = [r for r in scored if AT_LOOKUP not in r.matched]
    run.notes.append(
        f"{AT_LOOKUP}: {len(unplaced)} of {len(scored)} requests could not be placed."
        f" {sum(r.had_to_store for r in unplaced)} of them did store blocks, which the feed has under another text, too"
        " late or not at all."
    )
    if run.index_bytes:
        routed = [r for r in run.text if r.worker is not None]
        run.notes.append(
            f"Replay check: V0 at the run's own {run.index_bytes} bytes repeats the gateway's logged match for"
            f" {sum(r.matched[AS_RUN] == r.logged_match for r in routed)} of {len(routed)} text picks, and cost-aware"
            f" its worker for {sum(r.choice.get(AS_RUN) == r.worker for r in routed)}."
        )

    rows = []
    for part in SLICES:
        requests = [r for r in run.text if part in r.slices]
        if not requests:
            continue
        for name, source, by_tokenizer in VERSIONS:
            n, errors = measure(requests, source, None if by_tokenizer else average)
            picks = [r for r in requests if name in r.choice]
            other = sum(r.choice[name] != r.choice["V0"] for r in picks)
            counts = (len(picks), other) if picks else (None, None)
            rows.append(Row(run.name, part, name, run.feed_complete, len(requests), n, *counts, errors))
    return rows


class Size(NamedTuple):
    share: float  # of the engine's cache, at the run's measured bytes per token
    capacity_bytes: int
    errors: Errors


def sizes(run: Run, cache_blocks: int) -> list[Size]:
    """V0's error at several capacities, best first. Of equal errors, the one
    nearest to the engine's own size comes first."""
    average = run.bytes_per_token
    capacity = {str(s): int(cache_blocks * BLOCK_SIZE * average * s) for s in SHARES}
    Replay(run, lambda feed: {name: CacheView(run.workers, "lru", n) for name, n in capacity.items()}).play()
    found = [Size(s, capacity[str(s)], measure(run.text, str(s), average)[1]) for s in SHARES]
    return sorted(found, key=lambda x: (x.errors.mean_abs_error, abs(x.share - 1)))


# --- Reporting it


def table(header: Sequence[str], rows: Iterable[Sequence[object]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "| --- |" + " ---: |" * (len(header) - 1)]
    return lines + ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]


def facts(run: Run) -> list[str]:
    text, chat = run.text, [r for r in run.requests if r.kind == "chat"]
    unrouted = sum(r.worker is None for r in text)
    scored = sum(r.scored for r in text)
    return [
        f"- Text: {len(text)} requests, {scored} scored ({scored / len(text):.1%}). Not scored: {unrouted} that the"
        f" gateway's log does not have, {len(text) - scored - unrouted} without usage.",
        f"- Chat: {len(chat)} requests, {sum(r.scored for r in chat)} with usage. No version can read them.",
        f"- {run.bytes_per_token:.3f} bytes per token. Restarts: {len(run.starts) - 1} of the gateway,"
        f" {len(run.engine_restarts)} of an engine.",
        *(f"- {note}" for note in run.notes),
    ]


def report(runs: Sequence[Run], rows: Sequence[Row], label: str, cache_blocks: int, v0_bytes: int) -> str:
    lines = [
        f"# Index accuracy: {label}",
        "",
        f"Engine cache: {cache_blocks} blocks of {BLOCK_SIZE} tokens. V0: {v0_bytes} bytes.",
        "",
        "Errors are predicted minus reused tokens, at the moment of the pick. p95 over is the 95th percentile of the"
        " overprediction, 0 included. Other worker: picks where cost-aware would choose differently than with V0, on"
        f" the queue the run had. It does not say which choice was better. Restart slices cover {RECOVERY:g} s.",
        "",
        "V0 and V3 are converted to tokens differently. From V0 to V0 by tokenizer is what the average costs, and the"
        " live gateway would pay that with V3 too: see V3 by average.",
        "",
    ]
    header = ["Version", "Scored", "Coverage", "Mean abs error", "Bias", "p95 over", "Over by > 1 block", "Exact"]
    for run in runs:
        lines += [f"## {run.name}", "", *facts(run), ""]
        for part in SLICES:
            cells = [
                (
                    r.version,
                    r.scored,
                    f"{r.scored / r.requests:.1%}",
                    f"{r.errors.mean_abs_error:.1f}",
                    f"{r.errors.bias:+.1f}",
                    r.errors.p95_over,
                    f"{r.errors.over_by_more_than_a_block:.1%}",
                    f"{r.errors.exact:.1%}",
                    "" if r.picks is None else f"{r.other_than_v0} of {r.picks}",
                )
                for r in rows
                if (r.run, r.slice) == (run.name, part)
            ]
            if cells:
                lines += [f"### {run.name}: {part}", "", *table([*header, "Other worker"], cells), ""]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    s = sub.add_parser("size", help="find V0's capacity on a sizing run")
    s.add_argument("folder", type=Path)
    p = sub.add_parser("score", help="score every version on other runs, as Markdown")
    p.add_argument("folders", type=Path, nargs="+", help="one per run, which is called by the folder's name")
    p.add_argument("--tokenizer", type=Path, required=True, help="the model's tokenizer.json")
    p.add_argument("--v0-bytes", type=int, required=True, help="V0's capacity, from `size` on a run not scored here")
    p.add_argument("--label", required=True, help="what produced the runs, e.g. SIMULATED")
    p.add_argument("--csv", type=Path, help="write the rows here too")
    for command in (s, p):
        command.add_argument("--cache-blocks", type=int, required=True, help="blocks in one engine's cache")
    args = ap.parse_args()
    try:
        if args.command == "size":
            _size(args)
        else:
            _score(args)
    except (ValueError, OSError) as e:
        sys.exit(f"error: {e}")


def _size(args: argparse.Namespace) -> None:
    best, *_ = found = sizes(load_run(args.folder.name, args.folder), args.cache_blocks)
    found.sort(key=lambda x: x.share)
    cells = [(f"{s:.2f}", n, f"{e.mean_abs_error:.1f}", f"{e.bias:+.1f}", e.p95_over) for s, n, e in found]
    print("\n".join(table(["Share of the cache", "Bytes", "Mean abs error", "Bias", "p95 over"], cells)))
    if found[-1].errors.mean_abs_error == best.errors.mean_abs_error:
        print("\nWARNING: the largest capacity is as good, so this run never filled the cache and cannot size it.")
    print(f"\nBest: --v0-bytes {best.capacity_bytes}")


def _score(args: argparse.Namespace) -> None:
    if len({folder.name for folder in args.folders}) != len(args.folders):
        raise ValueError("every run needs a folder name of its own")
    tokens = load_tokens(args.tokenizer)
    runs = [load_run(folder.name, folder, tokens) for folder in args.folders]
    rows = [row for run in runs for row in score(run, args.cache_blocks, args.v0_bytes)]
    print(report(runs, rows, args.label, args.cache_blocks, args.v0_bytes))
    if args.csv:
        # The file can end up far from the report, so every line says what it is.
        about = {"label": args.label, "cache_blocks": args.cache_blocks, "v0_bytes": args.v0_bytes}
        lines = [about | asdict(row) | row.errors._asdict() for row in rows]
        with args.csv.open("w", newline="") as f:
            fields = [name for name in lines[0] if name != "errors"]
            writer = csv.DictWriter(f, fields, extrasaction="ignore", lineterminator="\n")
            writer.writeheader()
            writer.writerows({k: round(v, 4) if isinstance(v, float) else v for k, v in line.items()} for line in lines)


if __name__ == "__main__":
    main()
