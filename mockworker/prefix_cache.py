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

It can also keep a list of what it stored and evicted, as the events vLLM
publishes (BlockPool in vllm/v1/core/block_pool.py). A gateway turns the token
IDs in an event back into text, so there a token is one byte: ID n is byte n,
as in tokenizer.json next to this file, and a block has 256.

A request can ask for the cached blocks it reuses to be reported once more
(report_reuse, vLLM's kv_cache_report_mode "full"), so that a listener who came
late learns of them. That event looks like any other BlockStored, but no block
was created: there is still one to evict.

Three things differ from vLLM:

- The hash of a block is its key here, 16 bytes. vLLM sends 64-bit numbers,
  or bytes with VLLM_KV_EVENTS_USE_INT_BLOCK_HASHES=0.
- When a prompt is cached to its last block, vLLM computes that block again and
  reports a second copy. The mock keeps one.
- Because the mock lets in prompts that do not fit, it can evict when a request
  ends. vLLM evicts only to make room for a new block.
"""

from __future__ import annotations

import hashlib
from collections import Counter, OrderedDict
from typing import Any

BYTES_PER_TOKEN = 4
BLOCK_TOKENS = 64
_BLOCK_BYTES = BYTES_PER_TOKEN * BLOCK_TOKENS


def count_tokens(prompt: bytes) -> int:
    return -(-len(prompt) // BYTES_PER_TOKEN)


def _stored(prompt: bytes, blocks: list[bytes], start: int, end: int) -> dict[str, Any]:
    """The event for blocks[start:end] of a prompt."""
    return {
        "type": "BlockStored",
        "block_hashes": blocks[start:end],
        "parent_block_hash": blocks[start - 1] if start else None,
        "token_ids": list(prompt[start * _BLOCK_BYTES : end * _BLOCK_BYTES]),
        "block_size": _BLOCK_BYTES,
        "lora_id": None,
        "medium": "GPU",
        "lora_name": None,
        "extra_keys": [None] * (end - start),
        "group_idx": 0,
        "kv_cache_spec_kind": "full_attention",
    }


class PrefixCache:
    """capacity is in blocks; 0 disables the cache (every prompt is a miss).
    With events=True, call take_events() regularly: the list only grows."""

    def __init__(self, capacity: int = 0, events: bool = False) -> None:
        self.capacity = capacity
        self.queried_tokens = 0
        self.hit_tokens = 0
        self._held: Counter[bytes] = Counter()  # blocks of running requests, by how many use them
        self._idle: OrderedDict[bytes, None] = OrderedDict()  # cached but unused, next to evict first
        self._events: list[dict[str, Any]] | None = [] if events else None

    def admit(self, prompt: bytes, report_reuse: bool = False) -> tuple[list[bytes], int]:
        """Starts a request. Returns the blocks it holds, to give back to
        free(), and how many prompt tokens it has to compute."""
        tokens = count_tokens(prompt)
        if self.capacity == 0:
            return [], tokens
        blocks, key = [], b""
        for end in range(_BLOCK_BYTES, len(prompt) + 1, _BLOCK_BYTES):
            key = hashlib.blake2b(key + prompt[end - _BLOCK_BYTES : end], digest_size=16).digest()
            blocks.append(key)
        # A prompt is evicted from its end, so no block after the first missing
        # one is cached either.
        found = next(
            (n for n, key in enumerate(blocks) if key not in self._held and key not in self._idle), len(blocks)
        )
        # The last token is always computed, because its output is the first
        # generated token. So a fully cached prompt still misses one block.
        cached = min(found, max(tokens - 1, 0) // BLOCK_TOKENS) * BLOCK_TOKENS
        if self._events is not None and report_reuse and cached:
            # Before the evictions, as in vLLM: it reports while it looks the prompt up.
            self._events.append(_stored(prompt, blocks, 0, cached // BLOCK_TOKENS))
        for key in blocks:
            self._held[key] += 1
            self._idle.pop(key, None)
        self._evict()
        if self._events is not None and found < len(blocks):
            self._events.append(_stored(prompt, blocks, found, len(blocks)))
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
        self._evict()

    def _evict(self) -> None:
        while self._idle and len(self._held) + len(self._idle) > self.capacity:
            key, _ = self._idle.popitem(last=False)
            if self._events is not None:
                self._events.append({"type": "BlockRemoved", "block_hashes": [key], "medium": "GPU", "group_idx": 0})

    def reset(self) -> bool:
        """Empties the cache. Like vLLM, refuses while requests are running."""
        if self._held:
            return False
        self._idle.clear()
        if self._events is not None:
            self._events.append({"type": "AllBlocksCleared"})
        return True

    def keys(self) -> set[bytes]:
        """Every cached block."""
        return self._held.keys() | self._idle.keys()

    def take_events(self) -> list[dict[str, Any]]:
        """What changed since the last call, in order."""
        if not self._events:
            return []
        events, self._events = self._events, []
        return events
