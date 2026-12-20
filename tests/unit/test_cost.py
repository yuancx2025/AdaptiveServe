from __future__ import annotations

import math

import pytest

from gateway.cost import CostModel, Score, Work
from gateway.kvindex import MAX_OUTPUT_TOKENS, Prompt

# One byte per token, so the tests can count in tokens.
EXACT = {"bytes_per_token": 1.0}


@pytest.mark.parametrize(
    "kw",
    [
        {"prefill_ms_per_token": 0.0},
        {"prefill_ms_per_token": -0.1},
        {"prefill_ms_per_token": math.nan},
        {"decode_ms_per_token": math.inf},
        {"decode_ms_per_token": 0.0},
        {"bytes_per_token": 0.0},
        {"bytes_per_token": 0.5},
        {"bytes_per_token": 1e-310},  # would overflow the estimate on the first pick
        {"bytes_per_token": math.nan},
        {"bytes_per_token": math.inf},
        {"queue_weight": -0.1},
        {"queue_weight": math.nan},
        {"queue_weight": math.inf},
        {"default_output_tokens": 0},
        {"default_output_tokens": True},
        {"default_output_tokens": 2.5},
        {"default_output_tokens": MAX_OUTPUT_TOKENS + 1},
        {"default_output_tokens": 10**400},  # would overflow the score on the second pick
    ],
)
def test_rejects_bad_coefficients(kw: dict) -> None:
    with pytest.raises(ValueError, match="cost model"):
        CostModel(**kw)


def test_a_zero_queue_weight_is_allowed() -> None:
    assert CostModel(queue_weight=0.0).queue_weight == 0.0


@pytest.mark.parametrize(
    ("size", "matched", "max_tokens", "want"),
    [
        (1000, 0, 64, Work(250, 64)),  # 4 bytes per token by default
        (1001, 0, 64, Work(251, 64)),  # a partial token is a token
        (1000, 512, 64, Work(122, 64)),  # 128 tokens cached
        (1000, 514, 64, Work(122, 64)),  # 128.5 cached: the partial one is recomputed
        (1000, 4096, 64, Work(0, 64)),  # never more cached than the input
        (1000, 0, None, Work(250, 256)),  # no max_tokens: the default output
        (0, 0, None, Work(0, 256)),  # a prompt the index cannot read is still counted
    ],
)
def test_estimate(size: int, matched: int, max_tokens: int | None, want: Work) -> None:
    assert CostModel().estimate(Prompt(size, (), max_tokens), matched) == want


def test_score_leaves_out_the_new_requests_own_decode() -> None:
    m = CostModel(prefill_ms_per_token=0.5, decode_ms_per_token=2.0, queue_weight=0.25, **EXACT)
    s = m.score(reserved_prefill=100, reserved_decode=10, prompt=Prompt(300, (), 999), matched_bytes=100)
    assert s == Score(queue=0.25 * (0.5 * 100 + 2.0 * 10), prefill=0.5 * 200)
    assert s.total == s.queue + s.prefill


def test_week3_shape_at_queue_weight_1_leaves_the_cache_at_a_gap_of_2() -> None:
    """The plan's arithmetic (docs/plans/week4-cost-routing.md): a P2 request
    of 3,264 tokens, 3,072 of them cached on A, 64 out. Every request queued
    on A reserved 192 tokens of prefill and 64 of decode. With α = 1 and
    Report 03's cache on/off cost, A is worth 157 ms of prefill and each
    queued request costs 91, so A wins at a gap of 1 and loses at 2."""
    m = CostModel(prefill_ms_per_token=0.051, decode_ms_per_token=1.27, queue_weight=1.0, **EXACT)
    prompt = Prompt(3264, (), 64)

    def a_wins(gap: int) -> bool:
        a = m.score(192 * gap, 64 * gap, prompt, matched_bytes=3072)
        idle_b = m.score(0, 0, prompt, matched_bytes=0)
        return a.total < idle_b.total

    assert [a_wins(gap) for gap in range(4)] == [True, True, False, False]


def test_default_queue_weight_matches_prefix_awares_gap_of_8_on_that_shape() -> None:
    m = CostModel(**EXACT)
    prompt = Prompt(3264, (), 64)
    idle_b = m.score(0, 0, prompt, matched_bytes=0).total
    gaps = [g for g in range(20) if m.score(192 * g, 64 * g, prompt, matched_bytes=3072).total < idle_b]
    assert gaps == list(range(8)), "stays at a gap of 7, leaves at 8, like Affinity(load_gap=8)"
