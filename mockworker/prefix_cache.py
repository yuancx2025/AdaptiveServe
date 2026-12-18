"""A small model of vLLM's prefix cache, so routing by cache affinity can be
tested without a GPU.

It keeps the behaviour a router has to live with: prompts are cached in full
blocks, each block is identified by its content and everything before it, the
blocks of running requests cannot be evicted, and the rest are evicted least
recently used, the end of a prompt before its beginning.

A block counts as cached from the moment a request that computes it is let in,
not once it is computed. vLLM does the same (the end of allocate_slots() in
v0.34.0), so that requests scheduled in one step can share a prefix. In vLLM
the second request still ends that step together with the first. The mock has no
steps, so its second request can answer before the first one's prefill is over.

It has no tokenizer: a "token" is 4 bytes of prompt. Generated tokens are not
cached (vLLM does cache them), and a prompt that does not fit is let in anyway
(vLLM would queue it).
"""

from __future__ import annotations

import hashlib
from collections import Counter, OrderedDict

BYTES_PER_TOKEN = 4
BLOCK_TOKENS = 64
_BLOCK_BYTES = BYTES_PER_TOKEN * BLOCK_TOKENS


class PrefixCache:
    """capacity is in blocks; 0 disables the cache (every prompt is a miss)."""

    def __init__(self, capacity: int = 0) -> None:
        self.capacity = capacity
        self.queried_tokens = 0
        self.hit_tokens = 0
        self._held: Counter[bytes] = Counter()  # blocks of running requests, by how many use them
        self._idle: OrderedDict[bytes, None] = OrderedDict()  # cached but unused, next to evict first

    def admit(self, prompt: bytes) -> tuple[list[bytes], int]:
        """Starts a request. Returns the blocks it holds, to give back to
        free(), and how many prompt tokens it has to compute."""
        tokens = -(-len(prompt) // BYTES_PER_TOKEN)
        if self.capacity == 0:
            return [], tokens
        blocks, key = [], b""
        for end in range(_BLOCK_BYTES, len(prompt) + 1, _BLOCK_BYTES):
            key = hashlib.blake2b(key + prompt[end - _BLOCK_BYTES : end], digest_size=16).digest()
            blocks.append(key)
        cached = 0
        # The last token is always computed, because its output is the first
        # generated token. So a fully cached prompt still misses one block.
        for key in blocks[: max(tokens - 1, 0) // BLOCK_TOKENS]:
            if key not in self._held and key not in self._idle:
                break
            cached += BLOCK_TOKENS
        for key in blocks:
            self._held[key] += 1
            self._idle.pop(key, None)
        while self._idle and len(self._held) + len(self._idle) > self.capacity:
            self._idle.popitem(last=False)
        self.queried_tokens += tokens
        self.hit_tokens += cached
        return blocks, tokens - cached

    def free(self, blocks: list[bytes]) -> None:
        """Ends a request. Its blocks stay cached until they are evicted."""
        for key in reversed(blocks):  # the end of the prompt goes first
            self._held[key] -= 1
            if self._held[key] == 0:
                del self._held[key]
                self._idle[key] = None
        while self._idle and len(self._held) + len(self._idle) > self.capacity:
            self._idle.popitem(last=False)

    def reset(self) -> bool:
        """Empties the cache. Like vLLM, refuses while requests are running."""
        if self._held:
            return False
        self._idle.clear()
        return True
