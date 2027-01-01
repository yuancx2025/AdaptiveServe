"""What the gateway believes each worker has in its KV cache.

The Router asks one CacheView how much of a prompt each worker has, and tells
it where every prompt went and when each request is done. How long the view
assumes that a prompt it sent is cached is a setting, --index-speculation:

    none       it assumes nothing
    in-flight  until the prompt's request ends
    lru        until it would no longer fit in the worker's cache

Policies see only the answer, never the setting. Like the registry, this is
touched only on the event loop and nothing awaits.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from gateway.kvindex import InFlightIndex, NoIndex, PrefixIndex, Prompt

# Each takes the worker IDs and the size of a worker's cache, which only lru needs.
SPECULATIONS: dict[str, Callable[[list[str], int], NoIndex]] = {
    "none": lambda worker_ids, capacity_bytes: NoIndex(),
    "in-flight": lambda worker_ids, capacity_bytes: InFlightIndex(worker_ids),
    "lru": PrefixIndex,
}


class CacheView:
    def __init__(self, worker_ids: Iterable[str], speculation: str, capacity_bytes: int = 0) -> None:
        ids = list(worker_ids)
        self.speculation = speculation
        self._assumed = SPECULATIONS[speculation](ids, capacity_bytes)
        self._prompt_bytes = dict.fromkeys(ids, 0)
        self._matched_bytes = dict.fromkeys(ids, 0)

    def match(self, worker_id: str, epoch: int, prompt: Prompt) -> int:
        """How many leading bytes of the prompt the worker probably has cached.
        epoch is the worker's count of health changes."""
        return self._assumed.match(worker_id, epoch, prompt)

    def record(self, worker_id: str, prompt: Prompt, matched_bytes: int) -> None:
        """Notes that the prompt is being sent to this worker. matched_bytes is
        what match() said, kept as a running total to check against vLLM."""
        self._prompt_bytes[worker_id] += prompt.size
        self._matched_bytes[worker_id] += matched_bytes
        self._assumed.record(worker_id, prompt, matched_bytes)

    def release(self, worker_id: str, prompt: Prompt) -> None:
        """The request that record() was called for is done. Never raises."""
        self._assumed.release(worker_id, prompt)

    def snapshot(self, worker_id: str) -> dict[str, int]:
        return {
            "prompt_bytes": self._prompt_bytes[worker_id],
            "matched_bytes": self._matched_bytes[worker_id],
            "indexed_blocks": self._assumed.size(worker_id),
        }
