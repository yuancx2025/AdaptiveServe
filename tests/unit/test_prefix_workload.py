from __future__ import annotations

import re
from collections import Counter

import pytest

from benchmarks.cache_sim import shared_prefix_prompts, simulate
from benchmarks.prefix_workload import prompts, sequence


class FakeTokenizer:
    """Token N is the Nth " word"; a few tokens are not words, as in a real
    vocabulary."""

    def __init__(self, size: int = 2000) -> None:
        letters = "abcdefghijklmnopqrstuvwxyz"
        self.texts = [f" {letters[n // 676]}{letters[n // 26 % 26]}{letters[n % 26]}" for n in range(size)]
        self.texts[:3] = ["<s>", "ing", " Upper"]
        self.ids = {t: n for n, t in enumerate(self.texts)}
        self.vocab_size = size

    def decode(self, tokens: list[int]) -> str:
        return "".join(self.texts[t] for t in tokens)

    def encode(self, text: str, add_special_tokens: bool) -> list[int]:
        return [self.ids[w] for w in re.findall(r" [a-z]+", text)]


def test_uniform_sequence_uses_every_prefix_equally_in_mixed_order() -> None:
    order = sequence(prefixes=8, zipf=0, requests=80, seed=1)
    assert Counter(order) == {p: 10 for p in range(8)}
    assert order != sorted(order) and order != [i % 8 for i in range(80)]


def test_zipf_sequence_has_hot_prefixes() -> None:
    counts = Counter(sequence(prefixes=80, zipf=1.1, requests=1600, seed=1))
    assert counts[0] > 1600 / 80 * 8 and counts[0] > counts[10] > counts[70]


def test_the_seed_decides_the_file() -> None:
    def build(seed: int) -> list[str]:
        return prompts(FakeTokenizer(), sequence(4, 1.1, 20, seed), 32, 8, seed)

    assert build(1) == build(1) != build(2)


def test_prompts_share_exactly_their_prefix() -> None:
    tok = FakeTokenizer()
    order = [0, 1, 0]
    a, b, c = (tok.encode(t, add_special_tokens=False) for t in prompts(tok, order, 32, 8, seed=1))
    assert len(a) == len(b) == len(c) == 40
    assert a[:32] == c[:32] and a[32:] != c[32:] and a[:32] != b[:32]


def test_a_vocabulary_without_words_is_rejected() -> None:
    with pytest.raises(ValueError, match="one-token words"):
        prompts(FakeTokenizer(size=500), [0], 32, 8, seed=1)


def test_simulated_affinity_saves_prefill_when_one_cache_is_too_small() -> None:
    """Twenty prefixes of 8 blocks, 100 blocks of cache per worker."""
    load = shared_prefix_prompts(sequence(20, 0, 200, seed=1), 512, 64)
    spread, kept = (simulate(p, load, 8, 4, cache_blocks=100) for p in ("least-request", "prefix-aware"))
    assert kept["hit"] > spread["hit"] + 0.15
    assert kept["req_s"] > spread["req_s"]
