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


@dataclass(frozen=True)
class Prompt:
    """What routing knows about a request's prompt."""

    size: int = 0  # bytes; 0 if the request has no prompt the index can read
    blocks: tuple[bytes, ...] = ()


def read_prompt(path: str, body: bytes) -> Prompt:
    """The prompt of a /v1/completions request. Anything else (chat messages,
    token IDs, a malformed or very large body) is an empty Prompt, which
    matches nothing. Never raises: judging the request is the worker's job."""
    if path != "/v1/completions" or len(body) > MAX_BODY_BYTES:
        return Prompt()
    try:
        text = json.loads(body)["prompt"].encode("utf-8", "surrogatepass")
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return Prompt()
    blocks, key = [], b""
    for end in range(BLOCK_BYTES, min(len(text), MAX_INDEXED_BYTES) + 1, BLOCK_BYTES):
        key = hashlib.blake2b(key + text[end - BLOCK_BYTES : end], digest_size=16).digest()
        blocks.append(key)
    return Prompt(len(text), tuple(blocks))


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
        n = 0
        for key in prompt.blocks:
            if key not in cache.blocks:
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
        for key in reversed(prompt.blocks):
            cache.blocks[key] = None
            cache.blocks.move_to_end(key)
        while len(cache.blocks) > self.capacity:
            cache.blocks.popitem(last=False)

    def snapshot(self, worker_id: str) -> dict[str, int]:
        cache = self._workers[worker_id]
        return {
            "prompt_bytes": cache.prompt_bytes,
            "matched_bytes": cache.matched_bytes,
            "indexed_blocks": len(cache.blocks),
        }
