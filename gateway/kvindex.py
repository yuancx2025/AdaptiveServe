"""Guesses which prompt prefixes each worker has in its KV cache.

The gateway never sees a worker's cache. It remembers the prompts it sent to
each worker and assumes the worker keeps them for as long as they would fit
(docs/decisions/0006-prefix-routing.md). So every answer here is approximate.
Benchmarks compare the guesses with the hit counters vLLM exports.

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
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field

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


def read_prompt(path: str, body: bytes, index: bool = True) -> Prompt:
    """The prompt of a /v1/completions request, and its max_tokens. Anything
    else (chat messages, token IDs, a malformed or very large body) is an
    empty Prompt, which matches nothing. Never raises: judging the request is
    the worker's job. With index=False the prompt is measured but not cut
    into block keys, for a gateway that has no prefix index."""
    if path != "/v1/completions" or len(body) > MAX_BODY_BYTES:
        return Prompt()
    try:
        request = json.loads(body)
        text = request["prompt"].encode("utf-8", "surrogatepass")
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return Prompt()
    max_tokens = request.get("max_tokens")
    if type(max_tokens) is not int or max_tokens < 1:  # bool is an int subclass; True is not 1 token
        max_tokens = None
    elif max_tokens > MAX_OUTPUT_TOKENS:
        max_tokens = MAX_OUTPUT_TOKENS
    size = len(text)
    if not index:
        return Prompt(size, max_tokens=max_tokens)
    n = min(size, MAX_INDEXED_BYTES) // BLOCK_BYTES
    blocks, key = [b""] * n, b""
    digest = hashlib.blake2b
    for i, start in enumerate(range(0, n * BLOCK_BYTES, BLOCK_BYTES)):
        key = digest(key + text[start : start + BLOCK_BYTES], digest_size=16).digest()
        blocks[i] = key
    return Prompt(size, tuple(blocks), max_tokens)


@dataclass
class _WorkerCache:
    blocks: OrderedDict[bytes, None] = field(default_factory=OrderedDict)  # least recently used first
    epoch: int = 0
    prompt_bytes: int = 0
    matched_bytes: int = 0


class PrefixIndex:
    """One least-recently-used set of block keys per worker."""

    def __init__(self, worker_ids: Iterable[str], capacity_bytes: int) -> None:
        if capacity_bytes < BLOCK_BYTES:
            raise ValueError(f"prefix index capacity must be at least {BLOCK_BYTES} bytes, got {capacity_bytes}")
        self.capacity = capacity_bytes // BLOCK_BYTES  # blocks per worker
        self._workers = {i: _WorkerCache() for i in worker_ids}

    def match(self, worker_id: str, epoch: int, prompt: Prompt) -> int:
        """How many leading bytes of the prompt the worker probably has cached.

        epoch is the worker's count of health changes. A new value means the
        worker was away and may have restarted with an empty cache, so what
        the index knew about it is dropped."""
        cache = self._workers[worker_id]
        if cache.epoch != epoch:
            cache.epoch = epoch
            cache.blocks.clear()
        blocks = cache.blocks
        n = 0
        for key in prompt.blocks:
            if key not in blocks:
                break
            n += 1
        return n * BLOCK_BYTES

    def record(self, worker_id: str, prompt: Prompt, matched_bytes: int) -> None:
        """Notes that the prompt is being sent to this worker. matched_bytes is
        what match() said, kept as a running total to check against vLLM."""
        cache = self._workers[worker_id]
        cache.prompt_bytes += prompt.size
        cache.matched_bytes += matched_bytes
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

    def snapshot(self, worker_id: str) -> dict[str, int]:
        cache = self._workers[worker_id]
        return {
            "prompt_bytes": cache.prompt_bytes,
            "matched_bytes": cache.matched_bytes,
            "indexed_blocks": len(cache.blocks),
        }
