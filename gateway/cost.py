"""How much work a request is, and the cost-aware routing score.

The gateway sees bytes, not tokens, and never sees the GPU. So a request's
work is an estimate: input tokens from the prompt's size in bytes, minus what
the chosen worker probably has cached (the prefix index), plus the output
tokens it may generate (max_tokens). The registry keeps a ledger of this
estimate per worker, reserved when a request is routed and released when the
worker is done with it (docs/decisions/0007-cost-aware-routing.md).

The score is in milliseconds of GPU time if requests ran one at a time
("ms-equivalent"). It is a way to compare workers, not a latency forecast:
vLLM batches many requests, so a worker's queued work delays a new request
much less than its sum suggests. The queue weight scales for that, and is
fitted in the simulator, not derived.

Like the registry and the prefix index, this runs on the event loop: no I/O,
no await, nothing heavier than a few multiplications per worker.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from gateway.kvindex import MAX_OUTPUT_TOKENS, Prompt


@dataclass(frozen=True)
class Work:
    """Estimated work of one request on the worker it was sent to."""

    prefill_tokens: int = 0  # input the worker probably has to compute (not cached)
    decode_tokens: int = 0  # max_tokens, or the default when the request has none


NO_WORK = Work()


@dataclass(frozen=True)
class Score:
    """A candidate's cost-aware score and its two parts, in ms-equivalent."""

    queue: float  # queue weight × the work already reserved on the worker
    prefill: float  # this request's prefill on the worker, after its cached prefix

    @property
    def total(self) -> float:
        return self.queue + self.prefill


@dataclass(frozen=True)
class CostModel:
    """Coefficients for the work estimate and the score.

    Defaults come from Week 3's single-GPU runs (Report 03): 0.07256 ms per
    uncached prompt token (median TTFT against prompt length, one request at a
    time) and 1.27 ms per output token (a replica's aggregate decode rate at
    16 sequences). A queue weight of 0.3 makes cost-aware leave a cached
    replica at the same load gap as prefix-aware's 8 on Week 3's P2 request
    shape (3,264 tokens in, 3,072 shared, 64 out; tests/unit/test_cost.py).
    It is a starting point: Week 4 fits it in the simulator. Bytes per token
    depends on the text: about 4 for English prose, 7.25 for Week 3's
    synthetic prompts, so benchmarks pass the measured value.
    """

    prefill_ms_per_token: float = 0.07256
    decode_ms_per_token: float = 1.27
    queue_weight: float = 0.3
    bytes_per_token: float = 4.0
    default_output_tokens: int = 256

    def __post_init__(self) -> None:
        positive = {
            "prefill ms per token": self.prefill_ms_per_token,
            "decode ms per token": self.decode_ms_per_token,
        }
        for name, value in positive.items():
            if not (math.isfinite(value) and value > 0):
                raise ValueError(f"cost model {name} must be a positive number, got {value}")
        # Bounded on both sides like max_tokens, so the score's float
        # arithmetic cannot overflow (which would fail every pick). A token is
        # at least one byte of text on average.
        if not (math.isfinite(self.bytes_per_token) and self.bytes_per_token >= 1):
            raise ValueError(f"cost model bytes per token must be at least 1, got {self.bytes_per_token}")
        # A queue weight of 0 is allowed: it means follow the cache, ignore load.
        if not (math.isfinite(self.queue_weight) and self.queue_weight >= 0):
            raise ValueError(f"cost model queue weight must be zero or positive, got {self.queue_weight}")
        n = self.default_output_tokens
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAX_OUTPUT_TOKENS:
            raise ValueError(f"cost model default output tokens must be from 1 to {MAX_OUTPUT_TOKENS}, got {n}")

    def input_tokens(self, prompt: Prompt) -> int:
        return math.ceil(prompt.size / self.bytes_per_token)

    def cached_tokens(self, prompt: Prompt, matched_bytes: int) -> int:
        # Rounded down: a partly cached token is recomputed.
        return min(self.input_tokens(prompt), int(matched_bytes / self.bytes_per_token))

    def estimate(self, prompt: Prompt, matched_bytes: int) -> Work:
        """The work a request adds to the worker that has matched_bytes of its
        prompt cached. A request the index could not read (chat, token IDs, a
        malformed or very large body) has prefill 0: it is still counted, by
        its output."""
        decode = prompt.max_tokens if prompt.max_tokens is not None else self.default_output_tokens
        return Work(self.input_tokens(prompt) - self.cached_tokens(prompt, matched_bytes), decode)

    def score(self, reserved_prefill: int, reserved_decode: int, prompt: Prompt, matched_bytes: int) -> Score:
        """The new request's own decode cost is left out: it is the same on
        every worker, so it cannot change which one wins."""
        queue = self.queue_weight * (
            self.prefill_ms_per_token * reserved_prefill + self.decode_ms_per_token * reserved_decode
        )
        uncached = self.input_tokens(prompt) - self.cached_tokens(prompt, matched_bytes)
        return Score(queue, self.prefill_ms_per_token * uncached)
