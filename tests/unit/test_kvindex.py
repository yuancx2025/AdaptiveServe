from __future__ import annotations

import json

import pytest

from gateway.cacheview import CacheView
from gateway.kvindex import (
    BLOCK_BYTES,
    MAX_BODY_BYTES,
    MAX_INDEXED_BYTES,
    MAX_OUTPUT_TOKENS,
    PrefixIndex,
    Prompt,
    read_prompt,
)


def prompt(blocks: str, tail: str = "end") -> Prompt:
    """One full block per letter, then a partial block."""
    return read(json.dumps({"prompt": "".join(b * BLOCK_BYTES for b in blocks) + tail}).encode())


def read(body: bytes, path: str = "/v1/completions") -> Prompt:
    return read_prompt(path, body)


def matched(index: CacheView, p: Prompt, worker: str = "a", epoch: int = 0) -> int:
    return index.match(worker, epoch, p) // BLOCK_BYTES


def index(blocks: int = 100) -> CacheView:
    return CacheView(["a", "b"], "lru", blocks * BLOCK_BYTES)


def test_match_is_the_shared_leading_blocks() -> None:
    ix = index()
    ix.record("a", prompt("abc"), 0)
    assert matched(ix, prompt("abc")) == 3
    assert matched(ix, prompt("abcd")) == 3
    assert matched(ix, prompt("abx")) == 2
    assert matched(ix, prompt("xbc")) == 0, "a block counts only after the same beginning"
    assert matched(ix, prompt("", tail="short")) == 0
    assert matched(ix, prompt("abc"), worker="b") == 0, "each worker has its own cache"


def test_the_partial_last_block_is_ignored() -> None:
    assert prompt("ab", tail="one").blocks == prompt("ab", tail="other").blocks
    assert prompt("ab", tail="one").size == 2 * BLOCK_BYTES + 3


def test_size_counts_bytes_not_characters() -> None:
    assert read(json.dumps({"prompt": "é" * 200}).encode()).size == 400


def test_eviction_drops_the_oldest_prompt_from_its_end() -> None:
    ix = index(blocks=5)
    ix.record("a", prompt("abc"), 0)
    ix.record("a", prompt("xyz"), 0)  # 6 blocks: one too many
    assert matched(ix, prompt("abc")) == 2
    assert matched(ix, prompt("xyz")) == 3


def test_using_a_prefix_keeps_it() -> None:
    ix = index(blocks=4)
    ix.record("a", prompt("ab"), 0)
    ix.record("a", prompt("xy"), 0)
    ix.record("a", prompt("ab"), 0)  # used again, so "xy" is now the oldest
    ix.record("a", prompt("pq"), 0)
    assert (matched(ix, prompt("ab")), matched(ix, prompt("xy"))) == (2, 0)


def test_prompt_larger_than_the_cache_keeps_its_beginning() -> None:
    ix = index(blocks=2)
    ix.record("a", prompt("abcd"), 0)
    assert matched(ix, prompt("abcd")) == 2


def test_a_worker_that_was_away_is_forgotten() -> None:
    ix = index()
    for worker in "ab":
        ix.match(worker, 1, prompt("abc"))
        ix.record(worker, prompt("abc"), 0)
    assert matched(ix, prompt("abc"), epoch=3) == 0
    assert matched(ix, prompt("abc"), worker="b", epoch=1) == 3, "the other worker is unaffected"


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{",
        b"[]",
        b"null",
        b'"prompt"',
        b"\xff\xfe",
        b'{"messages": [{"role": "user", "content": "hi"}]}',
        b'{"prompt": [1, 2, 3]}',
        b'{"prompt": null}',
        b"[" * 100_000,
        json.dumps({"prompt": "x" * MAX_BODY_BYTES}).encode(),
    ],
    ids=["empty", "cut", "list", "null", "string", "not-utf8", "chat", "token-ids", "null-prompt", "deep", "huge"],
)
def test_unreadable_prompts_match_nothing(body: bytes) -> None:
    assert read(body) == Prompt()


def test_other_endpoints_have_no_prompt() -> None:
    assert read(b'{"prompt": "hi"}', path="/v1/embeddings") == Prompt()


def test_lone_surrogates_are_readable() -> None:
    assert read(b'{"prompt": "\\ud800"}').size == 3


def test_long_prompts_are_indexed_by_their_beginning() -> None:
    p = read(json.dumps({"prompt": "x" * (MAX_INDEXED_BYTES + 1000)}).encode())
    assert len(p.blocks) == MAX_INDEXED_BYTES // BLOCK_BYTES
    assert p.size == MAX_INDEXED_BYTES + 1000


def test_totals_add_up() -> None:
    ix = index()
    p = prompt("abc")
    ix.record("a", p, 0)
    ix.record("a", p, 3 * BLOCK_BYTES)
    assert ix.snapshot("a") == {"prompt_bytes": 2 * p.size, "matched_bytes": 3 * BLOCK_BYTES, "indexed_blocks": 3}


def test_rejects_a_capacity_below_one_block() -> None:
    with pytest.raises(ValueError, match="capacity"):
        PrefixIndex(["a"], BLOCK_BYTES - 1)


@pytest.mark.parametrize(
    ("value", "want"),
    [
        (16, 16),
        (1, 1),
        (MAX_OUTPUT_TOKENS + 1, MAX_OUTPUT_TOKENS),  # clamped, so the cost score cannot overflow
        (10**400, MAX_OUTPUT_TOKENS),
        (0, None),
        (-5, None),
        (16.0, None),
        ("16", None),
        (True, None),
        (None, None),
    ],
)
def test_max_tokens_is_read_in_the_same_parse(value: object, want: int | None) -> None:
    assert read(json.dumps({"prompt": "hi", "max_tokens": value}).encode()).max_tokens == want


def test_max_tokens_missing_is_none() -> None:
    assert read(b'{"prompt": "hi"}').max_tokens is None


def test_without_an_index_the_prompt_is_measured_but_not_hashed() -> None:
    body = json.dumps({"prompt": "x" * 5 * BLOCK_BYTES, "max_tokens": 7}).encode()
    assert read_prompt("/v1/completions", body, index=False) == Prompt(5 * BLOCK_BYTES, (), 7)
    assert len(read_prompt("/v1/completions", body).blocks) == 5
