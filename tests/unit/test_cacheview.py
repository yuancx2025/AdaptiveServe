"""CacheView under each speculation setting. What lru remembers and evicts is
in test_kvindex.py, which runs through a CacheView too."""

from __future__ import annotations

import json

import pytest

from gateway.cacheview import SPECULATIONS, CacheView
from gateway.kvindex import BLOCK_BYTES, Prompt, read_prompt


def prompt(blocks: str) -> Prompt:
    """One full block per letter, then a partial block."""
    text = "".join(b * BLOCK_BYTES for b in blocks) + "end"
    return read_prompt("/v1/completions", json.dumps({"prompt": text}).encode())


def view(speculation: str) -> CacheView:
    return CacheView(["a", "b"], speculation, 100 * BLOCK_BYTES)


def matched(v: CacheView, blocks: str, worker: str = "a", epoch: int = 0) -> int:
    return v.match(worker, epoch, prompt(blocks)) // BLOCK_BYTES


@pytest.mark.parametrize(("speculation", "running", "ended"), [("none", 0, 0), ("in-flight", 3, 0), ("lru", 3, 3)])
def test_how_long_a_prompt_is_assumed_cached(speculation: str, running: int, ended: int) -> None:
    v = view(speculation)
    v.record("a", prompt("abc"), 0)
    assert matched(v, "abcd") == running
    assert matched(v, "abcd", worker="b") == 0, "each worker has its own cache"
    v.release("a", prompt("abc"))
    assert matched(v, "abcd") == ended


def test_a_shared_beginning_stays_until_its_last_request_ends() -> None:
    v = view("in-flight")
    for p in ("abx", "aby", "abx"):
        v.record("a", prompt(p), 0)
    assert v.snapshot("a")["indexed_blocks"] == 4, "a, b, x and y, however many requests share them"
    v.release("a", prompt("abx"))
    assert matched(v, "abx") == 3, "another request with the same prompt is still running"
    v.release("a", prompt("abx"))
    assert (matched(v, "abx"), matched(v, "aby")) == (2, 3)
    v.release("a", prompt("aby"))
    assert (matched(v, "aby"), v.snapshot("a")["indexed_blocks"]) == (0, 0)


def test_in_flight_prompts_survive_a_failed_health_check() -> None:
    """The request may well still be running there. If it was cut off, its own
    release takes the prompt out."""
    v = view("in-flight")
    v.record("a", prompt("abc"), 0)
    assert matched(v, "abc", epoch=2) == 3


def test_a_release_without_a_record_changes_nothing() -> None:
    v = view("in-flight")
    v.record("a", prompt("ab"), 0)
    v.release("a", prompt("xyz"))
    v.release("b", prompt("ab"))
    assert matched(v, "ab") == 2
    assert matched(v, "ab", worker="b") == 0
    v.record("b", prompt("ab"), 0)
    assert matched(v, "ab", worker="b") == 2, "the stray release left no debt behind"


@pytest.mark.parametrize("speculation", SPECULATIONS)
def test_totals_are_kept_under_every_setting(speculation: str) -> None:
    v, p = view(speculation), prompt("abc")
    v.record("a", p, 0)
    v.record("a", p, 2 * BLOCK_BYTES)
    v.release("a", p)
    got = v.snapshot("a")
    assert (got["prompt_bytes"], got["matched_bytes"]) == (2 * p.size, 2 * BLOCK_BYTES), "a release keeps the totals"
    assert v.snapshot("b") == {"prompt_bytes": 0, "matched_bytes": 0, "indexed_blocks": 0}
