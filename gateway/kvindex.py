"""Guesses which prompt prefixes each worker has in its KV cache.

The gateway never sees a worker's cache. It remembers the prompts it sent to
each worker and assumes the worker keeps them, either for as long as they would
fit (docs/decisions/0006-prefix-routing.md) or only while their requests run.
So every answer here is approximate. Benchmarks compare the guesses with the
hit counters vLLM exports. The Router uses these through gateway.cacheview.

A prompt is cut into fixed blocks of bytes, and each block's key is a hash of
the block and the key before it. Two prompts therefore share a key exactly
when they are identical up to the end of that block, and the shared prefix of
a prompt is the number of leading keys a worker already has. The last partial
block is dropped. Keys are never logged and never leave the process.

Like the registry, this is touched only on the event loop and nothing awaits.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, OrderedDict
from collections.abc import Callable, Container, Iterable
from dataclasses import dataclass, field
from typing import Any

BLOCK_BYTES = 256  # about 64 tokens of English, which is the vLLM block size in our setup
# Parsing and hashing run on the event loop, so both are bounded. Larger bodies
# are routed without a prefix; longer prompts match on their beginning only.
MAX_BODY_BYTES = 1 << 20
MAX_INDEXED_BYTES = 128 << 10
# max_tokens is clamped to this, so one absurd value cannot overflow the
# float arithmetic of the cost score (which would fail every later pick).
MAX_OUTPUT_TOKENS = 1 << 20


@dataclass(frozen=True)
class Prompt:
    """What routing knows about a request's prompt."""

    size: int = 0  # bytes; 0 if the request has no prompt the index can read
    blocks: tuple[bytes, ...] = ()
    # The request's max_tokens if it is an integer of at least 1, else None
    # (unset, or a value the worker will reject or default).
    max_tokens: int | None = None
    # False if the engine does not look this prompt up by its text alone.
    by_text: bool = True
    # Its beginning as sent, for an index that matches text (gateway.observed).
    # Empty unless asked for. Never log it.
    text: bytes = field(default=b"", repr=False)


def read_prompt(path: str, body: bytes, index: bool = True, text: bool = False) -> Prompt:
    """The prompt of a /v1/completions request, and its max_tokens. Anything
    else (chat messages, token IDs, a malformed or very large body) is an
    empty Prompt, which matches nothing. Never raises: judging the request is
    the worker's job. With index=False the prompt is measured but not cut
    into block keys, for a gateway that has no prefix index. With text=True it
    carries its first MAX_INDEXED_BYTES too."""
    if path != "/v1/completions" or len(body) > MAX_BODY_BYTES:
        return Prompt()
    try:
        request = json.loads(body)
        prompt = request["prompt"].encode("utf-8", "surrogatepass")
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return Prompt()
    max_tokens = request.get("max_tokens")
    if type(max_tokens) is not int or max_tokens < 1:  # bool is an int subclass; True is not 1 token
        max_tokens = None
    elif max_tokens > MAX_OUTPUT_TOKENS:
        max_tokens = MAX_OUTPUT_TOKENS
    size = len(prompt)
    n = min(size, MAX_INDEXED_BYTES) // BLOCK_BYTES if index else 0
    blocks, key = [b""] * n, b""
    digest = hashlib.blake2b
    for i, start in enumerate(range(0, n * BLOCK_BYTES, BLOCK_BYTES)):
        key = digest(key + prompt[start : start + BLOCK_BYTES], digest_size=16).digest()
        blocks[i] = key
    kept = prompt[:MAX_INDEXED_BYTES] if text else b""
    return Prompt(size, tuple(blocks), max_tokens, _looked_up_by_text(request), kept)


def _looked_up_by_text(request: dict[str, Any]) -> bool:
    """Whether vLLM would reuse any cached block with the same text for this
    request. A cache salt sets it apart, log-probabilities of the prompt need
    every token computed, and a truncated prompt starts somewhere else. (A LoRA
    adapter does too, but only the worker knows which model names are one.)"""
    if any(request.get(k) is not None for k in ("cache_salt", "prompt_logprobs", "truncate_prompt_tokens")):
        return False
    return not (request.get("echo") and request.get("logprobs") is not None)


def _leading_bytes(prompt: Prompt, cached: Container[bytes]) -> int:
    n = 0
    for key in prompt.blocks:
        if key not in cached:
            break
        n += 1
    return n * BLOCK_BYTES


class NoIndex:
    """Assumes nothing about the prompts a worker was sent. The indexes below
    change that, each with its own idea of how long a prompt stays cached."""

    def match(self, worker_id: str, epoch: int, prompt: Prompt) -> int:
        """How many leading bytes of the prompt the worker probably has cached."""
        return 0

    def record(self, worker_id: str, prompt: Prompt, matched_bytes: int) -> None:
        """The prompt is being sent to this worker. matched_bytes is what
        match() said: it may save time, but must not change the result."""

    def release(self, worker_id: str, prompt: Prompt, generation: int) -> None:
        """A request recorded with this prompt is done. generation is the
        worker's when it was recorded. Must not raise."""

    def size(self, worker_id: str) -> int:
        """How many blocks the worker is assumed to have."""
        return 0


class InFlightIndex(NoIndex):
    """Assumes a worker has a prompt while a request with it is in flight.

    Keys are counted, because requests with the same beginning share them.
    Health changes don't matter here: a request that is still running keeps
    its blocks, and one that was cut off releases its own keys.

    A new engine process does matter: it has none of those prompts.
    generation() says which process a worker is on, if anything can tell. The
    keys of an older one are dropped, and its requests, which can end long
    after, release nothing."""

    def __init__(self, worker_ids: Iterable[str], generation: Callable[[str], int]) -> None:
        self._generation = generation
        self._workers = {i: (generation(i), Counter[bytes]()) for i in worker_ids}

    def _counts(self, worker_id: str) -> Counter[bytes]:
        recorded, counts = self._workers[worker_id]
        now = self._generation(worker_id)
        if recorded != now:
            counts = Counter()
            self._workers[worker_id] = (now, counts)
        return counts

    def match(self, worker_id: str, epoch: int, prompt: Prompt) -> int:
        return _leading_bytes(prompt, self._counts(worker_id))

    def record(self, worker_id: str, prompt: Prompt, matched_bytes: int) -> None:
        self._counts(worker_id).update(prompt.blocks)

    def release(self, worker_id: str, prompt: Prompt, generation: int) -> None:
        if generation != self._generation(worker_id):
            return
        counts = self._counts(worker_id)
        for key in prompt.blocks:
            # At 1 this was the last request with the key. Below 1 the release
            # matches no record(): the registry logs that bug, so only clamp.
            if counts[key] <= 1:
                del counts[key]
            else:
                counts[key] -= 1

    def size(self, worker_id: str) -> int:
        return len(self._counts(worker_id))


@dataclass
class _WorkerCache:
    blocks: OrderedDict[bytes, None] = field(default_factory=OrderedDict)  # least recently used first
    epoch: int = 0


class PrefixIndex(NoIndex):
    """Assumes a worker keeps a prompt for as long as it would fit: one
    least-recently-used set of block keys per worker."""

    def __init__(self, worker_ids: Iterable[str], capacity_bytes: int) -> None:
        if capacity_bytes < BLOCK_BYTES:
            raise ValueError(f"prefix index capacity must be at least {BLOCK_BYTES} bytes, got {capacity_bytes}")
        self.capacity = capacity_bytes // BLOCK_BYTES  # blocks per worker
        self._workers = {i: _WorkerCache() for i in worker_ids}

    def match(self, worker_id: str, epoch: int, prompt: Prompt) -> int:
        """epoch is the worker's count of health changes. A new value means the
        worker was away and may have restarted with an empty cache, so what
        the index knew about it is dropped."""
        cache = self._workers[worker_id]
        if cache.epoch != epoch:
            cache.epoch = epoch
            cache.blocks.clear()
        return _leading_bytes(prompt, cache.blocks)

    def record(self, worker_id: str, prompt: Prompt, matched_bytes: int) -> None:
        cache = self._workers[worker_id]
        # The beginning of a prompt becomes the most recent, so eviction eats
        # prompts from their end, as vLLM does. A prefix without its first
        # block could never match.
        blocks = cache.blocks
        move = blocks.move_to_end
        known = min(len(prompt.blocks), max(0, matched_bytes // BLOCK_BYTES))
        # Only the leading match is known to be present. Later keys can still
        # exist, so check membership before inserting or refreshing them.
        for key in reversed(prompt.blocks[known:]):
            if key in blocks:
                move(key)
            else:
                blocks[key] = None
        for key in reversed(prompt.blocks[:known]):
            try:
                move(key)
            except KeyError:
                blocks[key] = None
        while len(blocks) > self.capacity:
            blocks.popitem(last=False)

    def size(self, worker_id: str) -> int:
        return len(self._workers[worker_id].blocks)
