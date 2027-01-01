"""The offline scorer, on small synthetic recordings. SIMULATED throughout.

A token is one letter, which stands for that letter four times. So 64 tokens
are one engine block and also one of the gateway's 256-byte blocks, a token is
4 bytes on average, and the right error of every version can be counted by hand.
"""

from __future__ import annotations

import csv
import hashlib
import json
import random
import sys
from collections import OrderedDict
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import msgspec
import pytest

from benchmarks import index_replay
from benchmarks.index_replay import AT_LOOKUP, Row, Tokens, load_run, score, sizes
from gateway.kvevents import Frame, write_frames
from gateway.observed import ObservedIndex

T0 = 1_800_000_000.0  # recordings use the wall clock; the tests count seconds from here
LETTERS = "abcdefghijklmnopqrstuvwxyz"
TOKEN_BYTES = {n: x.encode() * 4 for n, x in enumerate(LETTERS)}
ROOMY = 100  # blocks: more than any hand-written recording uses


def encode(text: str) -> list[int]:
    return [LETTERS.index(x) for x in text[::4]]


TOKENS = Tokens(TOKEN_BYTES, encode)


def blocks(letters: str) -> str:
    """The tokens of one block per letter."""
    return "".join(x * 64 for x in letters)


def engine_hash(tokens: str) -> bytes:
    return hashlib.sha256(tokens.encode()).digest()


def stored(tokens: str, known: int = 0) -> dict[str, Any]:
    """The whole blocks of `tokens` after the first `known`, as vLLM reports them."""
    count = len(tokens) // 64
    return {
        "type": "BlockStored",
        "block_hashes": [engine_hash(tokens[: 64 * n]) for n in range(known + 1, count + 1)],
        "parent_block_hash": engine_hash(tokens[: 64 * known]) if known else None,
        "token_ids": [LETTERS.index(x) for x in tokens[64 * known : 64 * count]],
        "block_size": 64,
        "medium": "GPU",
        "group_idx": 0,
    }


def removed(tokens: str) -> dict[str, Any]:
    """The last block of `tokens`."""
    return {"type": "BlockRemoved", "block_hashes": [engine_hash(tokens)], "medium": "GPU", "group_idx": 0}


class Recording:
    """The four files of a run, by a gateway started at 0 with `config`."""

    def __init__(self, **config: Any) -> None:
        self.workload: list[dict[str, Any]] = []
        self.trace: list[dict[str, Any]] = []
        self.log: list[dict[str, Any]] = []
        self.frames: list[Frame] = []
        self.seq = {"a": 0, "b": 0}
        self.gateway_starts(0.0, **config)

    def _log(self, at: float, msg: str, **fields: Any) -> None:
        time = datetime.fromtimestamp(T0 + at, UTC).isoformat(timespec="milliseconds")
        self.log.append({"time": time, "level": "INFO", "msg": msg, **fields})

    def gateway_starts(self, at: float, **config: Any) -> None:
        self._log(at, "listening", workers={"a": "http://a", "b": "http://b"}, **config)

    def health(self, at: float, worker: str, to: str) -> None:
        self._log(at, "worker health changed", worker=worker, to=to)

    def request(
        self,
        name: str,
        tokens: str,
        at: float,
        until: float,
        cached: int | None,
        *,
        worker: str = "a",
        group: str | None = None,
        logged: int = 0,
        width: int = 4,
    ) -> None:
        """One served by `worker`. cached None: it ended without usage."""
        prompt = "".join(x * width for x in tokens)
        self.workload.append({"id": name, "at": at, "kind": "text", "group": group, "max_tokens": 1, "prompt": prompt})
        self._served(name, "text", at, until, worker, None if cached is None else len(tokens), cached)
        self.log[-1] |= {"prompt_bytes": len(prompt), "prefix_matched_bytes": logged}

    def chat(self, name: str, at: float, until: float, cached: int, group: str | None = None) -> None:
        messages = [{"role": "user", "content": "hello"}]
        self.workload.append(
            {"id": name, "at": at, "kind": "chat", "group": group, "max_tokens": 1, "messages": messages}
        )
        self._served(name, "chat", at, until, "a", 100, cached)

    def _served(self, name: str, kind: str, at: float, until: float, worker: str, size: Any, cached: Any) -> None:
        self.trace.append(
            {
                "id": name,
                "kind": kind,
                "worker": worker,
                "prompt_tokens": size,
                "cached_tokens": cached,
                "outcome": "ok" if size else "client_cancelled",
            }
        )
        self.only_logged(name, at, until, worker)

    def only_logged(self, name: str, at: float, until: float, worker: str) -> None:
        """A request that the workload does not have, such as a warm-up."""
        self._log(
            until,
            "request finished",
            request_id=name,
            worker=worker,
            routed_at=T0 + at,
            released_at=T0 + until,
            prompt_bytes=0,
            prefix_matched_bytes=0,
        )

    def batch(self, at: float, *events: dict[str, Any], worker: str = "a") -> None:
        payload = msgspec.msgpack.encode([T0 + at, list(events), 0])
        self.frames.append(Frame(worker, self.seq[worker], T0 + at, payload))
        self.seq[worker] += 1

    def engine_restarts(self, worker: str = "a") -> None:
        self.seq[worker] = 0

    def save(self, folder: Path) -> Path:
        folder.mkdir(exist_ok=True)
        self.log.sort(key=lambda row: row["time"])
        for name in ("workload", "trace"):
            (folder / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in getattr(self, name)))
        log = ["not JSON: a traceback, say\n", *(json.dumps(r) + "\n" for r in self.log)]
        (folder / "gateway.log").write_text("".join(log))
        (folder / "frames.jsonl").write_text("")
        write_frames(folder / "frames.jsonl", self.frames)
        return folder

    def score(
        self, folder: Path, cache_blocks: int = ROOMY, v0_bytes: int = ROOMY * 256, tokens: Tokens = TOKENS
    ) -> Scores:
        run = load_run("run", self.save(folder), tokens)
        return Scores(score(run, cache_blocks, v0_bytes), run.notes)


class Scores:
    def __init__(self, rows: list[Row], notes: list[str]) -> None:
        self.rows = {(r.slice, r.version): r for r in rows}
        self.notes = "\n".join(notes)

    def total(self, version: str, part: str = "all") -> int:
        """Predicted minus reused tokens, summed. In most recordings only one
        request can go wrong, so this is its error."""
        row = self.rows[part, version]
        return round(row.errors.bias * row.scored) if row.scored else 0

    def totals(self) -> dict[str, int]:
        return {version: self.total(version) for part, version in self.rows if part == "all"}


EXACT = dict.fromkeys(("V0", "V0 tokens x4", "V1", "V2", "V3", "V0 by tokenizer", "V3 by average", "V2 at lookup"), 0)


def test_a_late_event_costs_the_feed_a_match_unless_something_is_assumed(tmp_path) -> None:
    """The second request arrives after the first ended and before the engine's
    report of it. Whatever still assumes the first prompt is right."""
    r = Recording()
    r.request("r1", blocks("abcdx"), 1.0, 2.0, cached=0)
    r.request("r2", blocks("abcdy"), 2.5, 3.5, cached=256)
    r.batch(3.0, stored(blocks("abcdx")))
    r.batch(3.2, stored(blocks("abcdy"), known=4))
    assert r.score(tmp_path).totals() == EXACT | {"V2": -256, "V3": -256, "V3 by average": -256}


def test_an_eviction_is_seen_only_through_the_feed(tmp_path) -> None:
    r = Recording()
    r.request("r1", blocks("abcdx"), 1.0, 2.0, cached=0)
    r.batch(1.5, stored(blocks("abcdx")))
    r.batch(4.0, removed(blocks("abcdx")), removed(blocks("abcd")), removed(blocks("abc")))
    r.request("r2", blocks("abcdy"), 10.0, 11.0, cached=128)
    r.batch(10.5, stored(blocks("abcdy"), known=2))
    guesses = dict.fromkeys(("V0", "V0 tokens x4", "V1", "V0 by tokenizer"), 128)
    assert r.score(tmp_path).totals() == EXACT | guesses


def test_the_errors_add_up_as_counted_by_hand(tmp_path) -> None:
    """20 requests. Ten bring a new prefix of 4 blocks, and V0 expects each of
    the other ten to reuse one of them."""
    r = Recording()
    reused = [0, 128, 192, *[256] * 7]  # V0 is over by 256, 128 and 64
    for n, (first, last) in enumerate(zip("abcdefghij", "klmnopqrst", strict=True)):
        r.request(f"new{n}", blocks(first * 4 + "y"), n + 0.0, n + 0.1, cached=192 if n == 5 else 0)  # and once short
        r.request(f"again{n}", blocks(first * 4 + last), n + 0.5, n + 0.6, cached=reused[n])
    row = r.score(tmp_path).rows["all", "V0"]
    assert row.scored == 20 and row.errors._asdict() == {
        "mean_abs_error": (256 + 128 + 64 + 192) / 20,
        "bias": (256 + 128 + 64 - 192) / 20,
        "p95_over": 128,  # the 19th of 20
        "over_by_more_than_a_block": 2 / 20,
        "exact": 16 / 20,
    }


def test_each_worker_has_a_cache_of_its_own(tmp_path) -> None:
    r = Recording()
    for n, worker in enumerate("ab"):
        r.request(f"new{n}", blocks("abcd" + "xy"[n]), 1.0 + n, 1.9 + n, cached=0, worker=worker)
        r.batch(1.5 + n, stored(blocks("abcd" + "xy"[n])), worker=worker)
    r.request("again", blocks("abcdz"), 3.0, 4.0, cached=256, worker="b")
    r.batch(3.5, stored(blocks("abcdz"), known=4), worker="b")
    assert r.score(tmp_path).totals() == EXACT


def test_every_guess_has_its_own_capacity(tmp_path) -> None:
    """An engine of 6 blocks, with 8 bytes per token. V1 counts blocks as it does
    and is right. V0 is given room for 5, and "tokens times 4" is room for 3."""
    r = Recording()
    for n, (tokens, cached) in enumerate([("abcd", 0), ("efgh", 0), ("abcd", 128)]):
        r.request(f"r{n}", blocks(tokens), 1.0 + n, 1.5 + n, cached, width=8)
    wide = Tokens({n: text * 2 for n, text in TOKEN_BYTES.items()}, lambda text: encode(text[::2]))
    s = r.score(tmp_path, cache_blocks=6, v0_bytes=5 * 512, tokens=wide)
    guesses = [s.total(version) for version in ("V0", "V0 by tokenizer", "V0 tokens x4", "V1")]
    assert guesses == [-64, -64, -128, 0]


def test_the_last_prompt_token_is_always_computed(tmp_path) -> None:
    """A repeat of a prompt of exactly 4 blocks. All of it is cached, and the
    engine reuses 3."""
    r = Recording()
    r.request("r1", blocks("abcd"), 1.0, 2.0, cached=0)
    r.batch(1.5, stored(blocks("abcd")))
    r.request("r2", blocks("abcd"), 3.0, 4.0, cached=192)
    assert r.score(tmp_path).totals() == EXACT


def test_at_one_instant_a_release_counts_and_a_batch_does_not(tmp_path) -> None:
    r = Recording()
    r.request("r1", blocks("abcdx"), 1.0, 2.0, cached=0, group="g")
    r.request("r2", blocks("abcdy"), 2.0, 2.0, cached=256, group="g")  # and is released in the instant it was picked
    r.batch(2.0, stored(blocks("abcdx")))
    r.batch(2.5, removed(blocks("abcdx")), removed(blocks("abcd")), removed(blocks("abc")), removed(blocks("ab")))
    r.request("r3", blocks("abcdz"), 3.0, 4.0, cached=64, group="g")
    s = r.score(tmp_path)
    assert ("burst", "V0") not in s.rows
    assert (s.total("V2"), s.total("V3")) == (-256, -256), "r2 knows of no batch, and r3 of no other request"


def burst(**config: Any) -> Recording:
    """The second request comes while the first is still being computed. The
    engine admits both in one step, so the second reuses what the first has."""
    r = Recording(**config)
    r.request("r1", blocks("abcdx"), 1.0, 3.0, cached=0, group="g")
    r.request("r2", blocks("abcdy"), 1.1, 2.9, cached=256, group="g", logged=1024)
    r.request("r3", blocks("mn"), 5.0, 6.0, cached=0, group="other")
    r.batch(2.0, stored(blocks("abcdx")), stored(blocks("abcdy"), known=4))
    return r


def test_only_assumptions_cover_a_burst(tmp_path) -> None:
    s = burst().score(tmp_path)
    assert s.totals() == EXACT | {"V2": -256}
    row = s.rows["burst", "V2"]
    assert (row.requests, row.errors.bias) == (1, -256), "r1 came first and r3 is of another group"
    assert row.errors.p95_over == 0, "too little is not an overprediction"


def test_a_request_without_usage_is_not_scored_but_still_counts_as_sent(tmp_path) -> None:
    r = Recording()
    r.request("r1", blocks("abcdx"), 1.0, 4.0, cached=None)
    r.request("r2", blocks("abcdy"), 2.0, 3.0, cached=256)
    r.chat("c1", 5.0, 6.0, cached=64)
    s = r.score(tmp_path)
    row = s.rows["all", "V0"]
    assert (row.requests, row.scored) == (2, 1), "and chat is not in these numbers"
    assert (s.total("V0"), s.total("V3"), s.total("V2")) == (0, 0, -256)


def restarted_engine() -> Recording:
    r = Recording()
    r.request("r1", blocks("abcdx"), 1.0, 2.0, cached=0)
    r.batch(1.5, stored(blocks("abcdx")))
    r.engine_restarts()
    r.request("r2", blocks("abcdy"), 9.0, 10.0, cached=0)
    r.batch(9.5, stored(blocks("abcdy")))
    r.request("r3", blocks("abcdz"), 11.0, 12.0, cached=256)
    r.batch(11.5, stored(blocks("abcdz"), known=4))
    return r


def test_an_engine_restart_nobody_noticed_misleads_until_its_first_batch(tmp_path) -> None:
    s = restarted_engine().score(tmp_path)
    fooled = dict.fromkeys(set(EXACT) - {"V2 at lookup"}, 256)
    assert s.totals() == EXACT | fooled, "r2 only: r3 is right for everyone"
    assert s.rows["engine restart", "V2"].requests == 2, "all but r1"


def test_a_worker_that_was_down_gets_no_credit_until_it_reports_again(tmp_path) -> None:
    r = restarted_engine()
    r.health(5.0, "a", "down")
    r.health(8.0, "a", "up")
    r.health(8.0, "b", "up")  # a worker that served nothing
    assert r.score(tmp_path).totals() == EXACT


def test_a_gateway_restart_loses_the_guesses_and_keeps_the_feed(tmp_path, caplog) -> None:
    r = Recording()
    r.request("r1", blocks("abcdx"), 1.0, 2.0, cached=0)
    r.batch(1.5, stored(blocks("abcdx")))
    r.request("r2", blocks("mn"), 1.1, 5.5, cached=0)  # its old gateway releases it after the new one started
    r.gateway_starts(5.0)
    r.request("r3", blocks("abcdy"), 6.0, 7.0, cached=256)
    r.request("r4", blocks("op"), 90.0, 91.0, cached=0)
    s = r.score(tmp_path)
    assert s.totals() == EXACT | dict.fromkeys(("V0", "V0 tokens x4", "V1", "V0 by tokenizer"), -256)
    assert s.rows["gateway restart", "V0"].requests == 1, "r4 came after the window"
    assert not caplog.records, "each gateway releases only its own reservations"


# --- When the engine looked a request up


def test_a_prefix_stored_in_parts_belongs_to_the_request_that_was_first(tmp_path) -> None:
    """r1 is computed in two steps, and all of it is a prefix of r2, which is
    looked up in the second."""
    r = Recording()
    r.request("r1", blocks("abcd") + "x" * 10, 1.0, 3.0, cached=0)
    r.request("r2", blocks("abcdy"), 1.1, 3.1, cached=256)
    r.batch(2.0, stored(blocks("ab")))
    r.batch(2.2, stored(blocks("abcd"), known=2), stored(blocks("abcdy"), known=4))
    s = r.score(tmp_path)
    assert (s.total(AT_LOOKUP), s.rows["all", AT_LOOKUP].scored) == (0, 2)


def test_blocks_begin_where_the_reuse_of_their_request_ended(tmp_path) -> None:
    """vLLM preempted r1 and computes it again, in parts. r2 waits, and its
    prompt begins with the first of them, but it will reuse 4 blocks."""
    r = Recording()
    r.request("r1", blocks("abcdx"), 1.0, 5.0, cached=0)
    r.batch(1.5, stored(blocks("abcdx")))
    r.request("r2", blocks("abcdy"), 2.0, 6.0, cached=256)
    r.batch(2.5, *(removed(blocks("abcdx"[:n])) for n in range(5, 0, -1)))
    r.batch(3.0, stored(blocks("ab")))
    r.batch(3.2, stored(blocks("abcdx"), known=2))
    r.batch(3.4, stored(blocks("abcdy"), known=4))
    s = r.score(tmp_path)
    assert (s.total(AT_LOOKUP), s.rows["all", AT_LOOKUP].scored) == (0, 2)


def test_blocks_belong_to_a_request_of_the_same_worker(tmp_path) -> None:
    r = Recording()
    r.request("on-a", blocks("abcdx"), 1.0, 3.0, cached=0)
    r.request("on-b", blocks("abcdx"), 1.1, 3.1, cached=0, worker="b")
    r.batch(1.5, stored(blocks("abcdx")), worker="b")
    r.batch(1.6, stored(blocks("abcdx")))
    s = r.score(tmp_path)
    assert (s.total(AT_LOOKUP), s.rows["all", AT_LOOKUP].scored) == (0, 2)


def test_slices_hold_only_what_they_are_about(tmp_path) -> None:
    """Requests without a group are no burst, and a worker that did not restart
    is not in the slice about restarts."""
    r = restarted_engine()
    r.request("on-b", blocks("mn"), 9.1, 10.0, cached=0, worker="b")
    r.batch(9.6, stored(blocks("mn")), worker="b")
    s = r.score(tmp_path)
    assert s.rows["engine restart", "V2"].requests == 2
    assert ("burst", "V2") not in s.rows


def test_the_same_question_about_several_documents(tmp_path) -> None:
    """The blocks of every question have the same text. Only what is in front of
    them tells whose they are: not those of the request that asks about the
    first document again, which waits in line and will store nothing."""
    r = Recording()
    documents = ["abc", "def", "ghi"]
    for n, document in enumerate([*documents, "abcxyz"]):
        r.request(f"document{n}", blocks(document), 1.0 + n, 1.5 + n, cached=192 if n == 3 else 0)
        r.batch(1.3 + n, stored(blocks(document), known=3 if n == 3 else 0))
    r.request("again", blocks("abcxyz") + "m" * 10, 10.0, 12.0, cached=384)
    for n, document in enumerate(documents[1:]):
        r.request(f"question{n}", blocks(document + "xyz"), 10.1 + n / 100, 12, cached=192)
        r.batch(10.5 + n / 10, stored(blocks(document + "xyz"), known=3))
    s = r.score(tmp_path)
    assert (s.total(AT_LOOKUP), s.rows["all", AT_LOOKUP].scored) == (0, 6)


def test_a_repeated_prompt_stores_its_last_block_again(tmp_path) -> None:
    """The engine computes the last token, so also the block it is in. That
    copy is r2's, although r1 has the same prompt and is still running."""
    r = Recording()
    r.request("r1", blocks("abcd"), 1.0, 3.0, cached=0)
    r.request("r2", blocks("abcd"), 1.1, 3.1, cached=192)
    r.batch(2.0, stored(blocks("abcd")), stored(blocks("abcd"), known=3))
    s = r.score(tmp_path)
    assert (s.total(AT_LOOKUP), s.rows["all", AT_LOOKUP].scored) == (0, 2)


@pytest.mark.parametrize("late", [-0.001, 0.001])
def test_a_response_can_end_before_the_batch_of_its_step_arrives(late: float, tmp_path) -> None:
    r = Recording()
    prompts = [blocks("abcd" + x) for x in "stuvwxyz"]
    for n, tokens in enumerate(prompts):
        r.request(f"r{n}", tokens, 1.0 + n / 100, 2.0, cached=256 if n else 0)
    r.batch(2.0 + late, stored(prompts[0]), *(stored(tokens, known=4) for tokens in prompts[1:]))
    row = r.score(tmp_path).rows["all", AT_LOOKUP]
    assert (row.scored, row.errors.exact) == (8, 1)


def test_a_request_that_stores_nothing_is_not_placed_and_does_not_stay(tmp_path) -> None:
    """All blocks of r2 are cached, so no event says when it was looked up. Once
    it is over it must not be taken for the one that stores them again."""
    r = Recording()
    r.request("r1", blocks("abcd") + "x" * 10, 1.0, 1.9, cached=0)
    r.batch(1.5, stored(blocks("abcd")))
    r.request("r2", blocks("abcd") + "y" * 10, 2.0, 3.0, cached=256)
    r.batch(4.0, *(removed(blocks("abcd"[:n])) for n in (4, 3, 2, 1)))
    r.request("r3", blocks("abcd") + "z" * 10, 5.0, 6.0, cached=0)
    r.batch(5.5, stored(blocks("abcd")))
    s = r.score(tmp_path)
    assert (s.total(AT_LOOKUP), s.rows["all", AT_LOOKUP].scored) == (0, 2)
    assert "V2 at lookup: 1 of 3 requests could not be placed. 0 of them did store blocks" in s.notes


def test_blocks_of_a_new_engine_process_are_not_an_old_requests(tmp_path) -> None:
    """r1 dies with its engine. The new one computes r2 in two parts, and the
    first is a prefix of both."""
    r = Recording()
    r.batch(0.5, stored(blocks("m")))
    r.request("r1", blocks("abcdx"), 1.0, 2.0, cached=None)
    r.engine_restarts()
    r.request("r2", blocks("abcdy"), 9.0, 10.0, cached=0)
    r.batch(9.4, stored(blocks("ab")))
    r.batch(9.5, stored(blocks("abcdy"), known=2))
    s = r.score(tmp_path)
    assert (s.total(AT_LOOKUP), s.rows["all", AT_LOOKUP].scored) == (0, 1)


def test_without_any_event_the_row_is_there_and_empty(tmp_path) -> None:
    r = Recording()
    r.request("r1", blocks("abcdx"), 1.0, 2.0, cached=0)
    s = r.score(tmp_path)
    assert s.rows["all", AT_LOOKUP].scored == 0
    assert "V2 at lookup: 1 of 1 requests could not be placed. 1 of them did store blocks" in s.notes


class Engine:
    """Keeps whole blocks, evicts the least recently used and reports both, in
    the order vLLM does: look up, evict, store."""

    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self.cache: OrderedDict[str, None] = OrderedDict()

    def admit(self, tokens: str) -> tuple[int, list[dict[str, Any]]]:
        chain = [tokens[: 64 * n] for n in range(1, len(tokens) // 64 + 1)]
        hits = 0
        while hits < (len(tokens) - 1) // 64 and chain[hits] in self.cache:
            hits += 1
        for block in chain[:hits]:
            self.cache.move_to_end(block)
        events = []
        while len(self.cache) + len(chain) - hits > self.capacity:
            events.append(removed(self.cache.popitem(last=False)[0]))
        for block in reversed(chain):
            self.cache[block] = None
            self.cache.move_to_end(block)
        return hits * 64, [*events, stored(tokens, known=hits)]


def prompts(rng: random.Random, count: int, prefixes: int = 6) -> list[str]:
    """A shared prefix of 1 to 5 blocks, then a block and a half of their own."""
    shared = [blocks("".join(rng.choices(LETTERS, k=rng.randint(1, 5)))) for _ in range(prefixes)]
    return [rng.choice(shared) + "".join(rng.choices(LETTERS, k=96)) for _ in range(count)]


def under_load(seed: int) -> Recording:
    """An engine of 24 blocks. Up to three requests per step, batches 30 ms after
    it, evictions all the time, and a chat in every four requests, which only
    the engine can read."""
    rng, r, engine = random.Random(seed), Recording(), Engine(capacity=24)
    arrivals = sorted(rng.uniform(0, 30) for _ in range(300))
    queue = list(zip(arrivals, prompts(rng, 300), strict=True))
    now = 0.0
    while queue:
        now = round(max(now + 0.1, queue[0][0] + 0.01), 3)
        admitted = [job for job in queue[:3] if job[0] < now]
        events = []
        for at, tokens in admitted:
            cached, reported = engine.admit(tokens)
            events += reported
            if rng.random() < 0.25:
                r.chat(f"r{at}", at, now + rng.uniform(0.2, 1), cached)
            else:
                r.request(f"r{at}", tokens, at, now + rng.uniform(0.2, 1), cached)
        r.batch(now + 0.13, *events)
        del queue[: len(admitted)]
    return r


@pytest.mark.parametrize("seed", range(3))
def test_at_lookup_the_matcher_agrees_with_an_engine_under_load(seed: int, tmp_path) -> None:
    s = under_load(seed).score(tmp_path, cache_blocks=24, v0_bytes=24 * 256)
    row = s.rows["all", AT_LOOKUP]
    assert row.scored == row.requests > 200 and row.errors.exact == 1
    for version in ("V0", "V2"):
        assert s.rows["all", version].errors.exact < 1, "or this run could not tell them apart"


@pytest.mark.parametrize("share", [0.2, 1])
def test_a_broken_matcher_cannot_hide(share: float, tmp_path, monkeypatch) -> None:
    """One that is a block short on some prompts: those must still be placed,
    and counted as wrong."""
    right = ObservedIndex.match

    def short(self: ObservedIndex, worker_id: str, prompt: Any) -> int:
        unlucky = random.Random(prompt.text).random() < share
        return max(right(self, worker_id, prompt) - 256 * unlucky, 0)

    monkeypatch.setattr(ObservedIndex, "match", short)
    row = under_load(0).score(tmp_path, cache_blocks=24).rows["all", AT_LOOKUP]
    assert row.scored == row.requests
    assert row.errors.exact < 1 - share / 2 and row.errors.bias < 0


# --- Routing decisions


def test_routing_decisions_use_the_queue_the_run_had(tmp_path) -> None:
    """While r1 runs on a, only a version that knows of its prompt sends r2
    after it. b is idle, so V2 goes there."""
    s = burst().score(tmp_path)
    others = {v: (row.other_than_v0, row.picks) for (part, v), row in s.rows.items() if part == "burst"}
    converted = dict.fromkeys(("V0 by tokenizer", "V3 by average", AT_LOOKUP), (None, None))
    assert others == dict.fromkeys(("V0", "V0 tokens x4", "V1", "V3"), (0, 1)) | {"V2": (1, 1)} | converted


COST_AWARE = {"policy": "cost-aware", "prefix_index_bytes": ROOMY * 256}


def test_the_queue_empties_and_ties_go_to_the_next_worker(tmp_path) -> None:
    """With this queue weight V0 avoids a while r1 runs there. Once a is idle
    again it goes back, and prompts nobody has go to the workers in turn."""
    r = burst(cost={"queue_weight": 30}, **COST_AWARE)
    r.request("r4", blocks("abcdz"), 7.0, 8.0, cached=256, logged=1024)
    r.request("r5", blocks("op"), 9.0, 10.0, cached=0, worker="b")
    r.request("r6", blocks("qr"), 11.0, 12.0, cached=0)
    s = r.score(tmp_path)
    assert s.rows["burst", "V2"].other_than_v0 == 0, "V0 avoids a as well"
    assert "logged match for 6 of 6 text picks, and cost-aware its worker for 4" in s.notes, "r2 and r3 were b's"


def test_the_replay_check_repeats_what_the_gateway_did(tmp_path) -> None:
    """Every pick here is the one the gateway would have made, for a reason of
    its own. V0's row has another capacity than the gateway had."""
    r = Recording(cost={"queue_weight": 2}, **(COST_AWARE | {"prefix_index_bytes": 6 * 256}))
    r.health(0.1, "a", "up")
    r.health(0.1, "b", "up")
    r.request("r1", blocks("abcdx"), 1.0, 2.0, cached=0)
    r.request("r2", blocks("abcdy"), 3.0, 5.0, cached=256, logged=1024)
    # r2 has one block to compute, by the match it was routed with. Were it all
    # five, b would be the better choice.
    r.request("r3", blocks("abcdz"), 4.0, 5.0, cached=256, logged=1024)
    r.request("r4", blocks("ef"), 6.0, 7.0, cached=0, worker="b")
    r.request("r5", blocks("gh"), 8.0, 9.0, cached=0)
    r.only_logged("warm-up", 10.0, 12.0, "b")  # keeps b busy, and makes a the next in turn
    r.request("r6", blocks("ijkl"), 11.0, 12.0, cached=0)
    r.request("r7", blocks("abcdw"), 13.0, 14.0, cached=0, worker="b")  # no longer fits in what a is assumed to have
    r.health(15.0, "a", "down")
    r.only_logged("probe", 16.0, 18.0, "b")
    r.request("r8", blocks("mn"), 17.0, 18.0, cached=0, worker="b")  # busy, but the only one there is
    s = r.score(tmp_path)
    assert "at the run's own 1536 bytes repeats the gateway's logged match for 8 of 8" in s.notes
    assert "its worker for 8" in s.notes
    assert "2 requests are only in the gateway's log" in s.notes


# --- V0's size


def sequential(seed: int, capacity: int, count: int = 200) -> Recording:
    rng, r, engine = random.Random(seed), Recording(), Engine(capacity)
    for n, tokens in enumerate(prompts(rng, count)):
        cached, events = engine.admit(tokens)
        r.request(f"r{n}", tokens, float(n), n + 0.5, cached)
        r.batch(n + 0.3, *events)
    return r


def test_a_sizing_run_finds_the_engines_capacity(tmp_path) -> None:
    """The fake engine evicts exactly as V0 assumes, so the right size has no error."""
    run = load_run("sizing", sequential(1, capacity=16).save(tmp_path))
    found = sizes(run, cache_blocks=16)
    assert (found[0].share, found[0].capacity_bytes, found[0].errors.mean_abs_error) == (1.0, 16 * 256, 0)
    bias = {x.share: x.errors.bias for x in found}
    assert bias[0.5] < 0 < bias[1.5], "too small forgets, too large hopes"


def test_with_one_request_at_a_time_the_feed_is_exact(tmp_path) -> None:
    assert sequential(2, capacity=16).score(tmp_path, cache_blocks=16, v0_bytes=16 * 256).totals() == EXACT


# --- The conversion to tokens


def test_v0_is_converted_with_the_average_and_the_others_with_the_tokenizer(tmp_path) -> None:
    """Token "a" is 4 bytes and "b" is 12. A run with both has an average that
    fits neither, and that is V0's error, not V3's."""
    table = TOKEN_BYTES | {1: b"b" * 12}
    r = Recording()
    for n, letter in enumerate("ab"):
        for i, end in enumerate("xy"):
            r.request(f"{n}{i}", blocks(letter * 4 + end), 10.0 * n + i, 10.0 * n + 9, cached=256 * i)
    for row, finished in zip(r.workload, [x for x in r.log if x["msg"] == "request finished"], strict=True):
        assert row["id"] == finished["request_id"]
        row["prompt"] = row["prompt"].replace("bbbb", "b" * 12)
        finished["prompt_bytes"] = len(row["prompt"])

    def encode_two(text: str) -> list[int]:
        return encode(text.replace("b" * 12, "bbbb"))

    s = r.score(tmp_path, v0_bytes=1 << 20, tokens=Tokens(table, encode_two))
    # (5 * 4 + 4 * 12 + 4) / 10 = 7.2 bytes per token.
    # a: 1024 bytes / 7.2 = 142 tokens, 2 blocks of 4. b: 3072 / 7.2 = 426, capped at 4 of 4.
    assert (s.total("V0"), s.total("V3 by average")) == (-128, -128)
    assert (s.total("V0 by tokenizer"), s.total("V1"), s.total("V3")) == (0, 0, 0)


# --- Files and command line


def tokenizer_file(folder: Path) -> Path:
    path = folder / "tokenizer.json"
    vocab = {x * 4: n for n, x in enumerate(LETTERS)}
    path.write_text(json.dumps({"decoder": {"type": "ByteLevel"}, "model": {"type": "BPE", "vocab": vocab}}))
    return path


def command(monkeypatch, *argv: object) -> None:
    monkeypatch.setattr(sys, "argv", ["index_replay", *map(str, argv)])
    index_replay.main()


def test_the_report_has_every_row_and_nothing_private(tmp_path, monkeypatch, capsys, caplog) -> None:
    class FakeTokenizer:
        from_file = staticmethod(lambda path: SimpleNamespace(encode=lambda text: SimpleNamespace(ids=encode(text))))

    monkeypatch.setitem(sys.modules, "tokenizers", SimpleNamespace(Tokenizer=FakeTokenizer))
    whole, cut_short = burst(), burst()
    whole.chat("c1", 7.0, 8.0, cached=64)
    whole.batch(7.5, stored(blocks("q")))
    cut_short.frames.clear()
    folders, out = [whole.save(tmp_path / "B8_r1"), cut_short.save(tmp_path / "B8_r2")], tmp_path / "scores.csv"
    options = ["--tokenizer", tokenizer_file(tmp_path), "--cache-blocks", ROOMY, "--v0-bytes", 9999]
    command(monkeypatch, "score", *folders, *options, "--label", "SIMULATED", "--csv", out)
    printed = capsys.readouterr()
    assert printed.out.startswith("# Index accuracy: SIMULATED")
    assert "3 requests, 3 scored (100.0%)" in printed.out and "Chat: 1 requests, 1 with usage" in printed.out
    complete, burst_table = printed.out.split("## B8_r2")[0].split("### B8_r1: burst")
    assert "INCOMPLETE" not in complete
    assert "| V2 | 1 | 100.0% | 256.0 | -256.0 | 0 | 0.0% | 0.0% | 1 of 1 |" in burst_table
    assert "| V3 | 1 | 100.0% | 0.0 | +0.0 | 0 | 0.0% | 100.0% | 0 of 1 |" in burst_table

    rows = list(csv.DictReader(out.open()))
    assert [row["version"] for row in rows if (row["run"], row["slice"]) == ("B8_r1", "all")] == list(EXACT)
    about = [tuple(row[k] for k in ("run", "label", "cache_blocks", "v0_bytes", "feed_complete")) for row in rows]
    assert set(about) == {
        ("B8_r1", "SIMULATED", str(ROOMY), "9999", "True"),
        ("B8_r2", "SIMULATED", str(ROOMY), "9999", "False"),
    }
    v2 = next(row for row in rows if (row["slice"], row["version"]) == ("burst", "V2"))
    assert (float(v2["bias"]), v2["other_than_v0"]) == (-256, "1")

    everything = out.read_text() + printed.out + printed.err + caplog.text
    secrets = ["aaaa", "xxxx", "hello", engine_hash(blocks("a")).hex(), "0, 0, 0", "[0"]
    assert not [secret for secret in secrets if secret in everything]


def test_what_the_scoring_command_refuses(tmp_path, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "tokenizers", None)
    options = ["--tokenizer", tokenizer_file(tmp_path), "--cache-blocks", 1, "--v0-bytes", 256, "--label", "SIMULATED"]
    with pytest.raises(SystemExit, match="needs the tokenizers package"):
        command(monkeypatch, "score", tmp_path / "run", *options)
    with pytest.raises(SystemExit, match="a folder name of its own"):
        command(monkeypatch, "score", tmp_path / "r1/P2", tmp_path / "r2/P2", *options)


def test_the_sizing_command_prints_the_capacity_to_freeze(tmp_path, monkeypatch, capsys) -> None:
    folder = sequential(1, capacity=16).save(tmp_path / "sizing")
    command(monkeypatch, "size", folder, "--cache-blocks", 16)
    assert f"Best: --v0-bytes {16 * 256}\n" in (out := capsys.readouterr().out) and "WARNING" not in out
    command(monkeypatch, "size", folder, "--cache-blocks", 5)
    assert "WARNING" in capsys.readouterr().out, "the best of these is the largest, so it proves nothing"


def two_workers() -> Recording:
    r = Recording()
    for n, last in enumerate("uvwxyz"):
        worker, new = "ab"[n % 2], n < 2
        r.request(f"r{n}", blocks("abcd" + last), 1.0 + n, 1.9 + n, cached=0 if new else 256, worker=worker)
        r.batch(1.5 + n, stored(blocks("abcd" + last), known=0 if new else 4), worker=worker)
    return r


@pytest.mark.parametrize(
    ("recorded", "note"),
    [
        (lambda frames: frames, None),
        (lambda frames: frames[:2] + frames[3:], "worker a has 1 numbers missing between its batches, and 0"),
        (lambda frames: frames[1:], "worker a has 1 numbers missing between its batches, and 0"),
        (
            lambda frames: [*frames, replace(frames[-1], seq=2, received_at=T0 + 8)],
            "worker b has 2 numbers missing between its batches, and 0",
        ),
        (lambda frames: frames[:3], "worker b has 0 numbers missing between its batches, and 2"),
        (lambda frames: frames[::2], "worker b has 0 numbers missing between its batches, and 3"),
    ],
    ids=["complete", "one lost", "the first lost", "lost after a restart", "stopped halfway", "a worker without any"],
)
def test_an_incomplete_feed_is_reported(recorded, note, tmp_path) -> None:
    r = two_workers()
    r.frames = recorded(r.frames)
    s = r.score(tmp_path)
    assert s.rows["all", "V3"].feed_complete is (note is None)
    assert (f"INCOMPLETE FEED: {note}" in s.notes) if note else ("INCOMPLETE" not in s.notes)


def test_batches_lost_just_before_an_engine_restart_are_reported(tmp_path) -> None:
    """No number is missing: the new process starts from 0 again."""
    for lost, note in ((False, None), (True, "worker a has 0 numbers missing between its batches, and 1")):
        r = Recording()
        r.request("r1", blocks("ab"), 1.0, 2.0, cached=0)
        r.batch(1.5, stored(blocks("ab")))
        r.request("r2", blocks("cd"), 3.0, 4.0, cached=0)
        if not lost:
            r.batch(3.5, stored(blocks("cd")))
        r.engine_restarts()
        r.request("r3", blocks("ef"), 9.0, 10.0, cached=0)
        r.batch(9.5, stored(blocks("ef")))
        r.request("r4", blocks("ef") + "x", 11.0, 12.0, cached=128)  # it has nothing to store
        s = r.score(tmp_path / str(lost))
        assert (f"INCOMPLETE FEED: {note}" in s.notes) if note else ("INCOMPLETE" not in s.notes)


def test_a_batch_that_was_held_back_counts_from_when_it_could_be_applied(tmp_path) -> None:
    """The recorder got number 1 live, then had to ask for number 0."""
    r = Recording()
    r.request("r1", blocks("abcdx"), 1.0, 2.0, cached=0)
    r.request("r2", blocks("abcdy"), 2.5, 2.6, cached=256)
    r.request("r3", blocks("abcdz"), 3.5, 3.6, cached=256)
    r.batch(3.0, stored(blocks("m")))
    r.batch(1.5, stored(blocks("abcdx")))
    assert r.score(tmp_path).total("V2") == -256, "r2 came too early to know"


def test_a_refusal_comes_after_the_pick_that_met_it(tmp_path) -> None:
    """The line's own time is cut to milliseconds, which is before that pick."""
    r = Recording(prefix_index_bytes=ROOMY * 256)
    r.health(0.1, "a", "up")
    r.health(0.1, "b", "up")
    r.request("r1", blocks("abcdx"), 1.0, 1.2, cached=0)
    r.request("r2", blocks("abcdy"), 2.0004, 2.0009, cached=None, logged=1024)
    r._log(2.0, "worker health changed", worker="a", to="down", reason="refused", changed_at=T0 + 2.0006)
    r.batch(1.1, stored(blocks("abcdx")))
    assert "logged match for 2 of 2 text picks, and cost-aware its worker for 2" in r.score(tmp_path).notes


@pytest.mark.parametrize(
    ("damage", "problem"),
    [
        (lambda r: r.trace[0].update(worker="b"), "went to a in the log and b in the trace"),
        (lambda r: r.log[1].update(prompt_bytes=7), "the workload is of another run"),
        (lambda r: r.log[1].pop("released_at"), "no routed_at or released_at"),
        (lambda r: r.log[1].update(first_worker="b", attempts=2), "was retried, so record with --retries 0"),
        (lambda r: r.log[1].update(first_worker="b", worker=None), "was retried, so record with --retries 0"),
        (
            lambda r: r.log[0].update(admission={"max_in_flight": 18}),
            "had a request limit, so record without --max-in-flight",
        ),
        (lambda r: r.log.append(r.log[1]), "in the gateway's log twice"),
        (lambda r: r.log.pop(0), "does not begin with its start"),
        (lambda r: r.frames.append(replace(r.frames[0], worker="replica-0")), "not started with a worker replica-0"),
        (lambda r: r.frames.append(Frame("a", 9, T0 + 9, b"\xc1")), "not a batch of vLLM cache events"),
        (lambda r: r.batch(9, stored(blocks("ab")) | {"block_size": 32, "block_hashes": [1, 2, 3, 4]}), "32 tokens"),
    ],
)
def test_files_that_do_not_belong_together_are_refused(damage, problem, tmp_path) -> None:
    r = burst()
    damage(r)
    with pytest.raises(ValueError, match=problem):
        r.score(tmp_path)
