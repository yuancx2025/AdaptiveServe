"""What the gateway believes each worker has in its KV cache.

The Router asks one CacheView how much of a prompt each worker has, and tells
it where every prompt went and when each request is done. How long the view
assumes that a prompt it sent is cached is a setting, --index-speculation:

    none       it assumes nothing
    in-flight  until the prompt's request ends
    lru        until it would no longer fit in the worker's cache

A view can also have a feed: what the engines themselves report
(gateway.observed). The answer is then whichever is longer, what we were told
or what we assume. Assumptions fill the time until the engine reports a prompt
that was just sent.

Policies see only the answer, never the setting. Like the registry, this is
touched only on the event loop and nothing awaits.
"""

from __future__ import annotations

from collections.abc import Iterable

from gateway.kvindex import InFlightIndex, NoIndex, PrefixIndex, Prompt
from gateway.observed import ObservedIndex

SPECULATIONS = ("none", "in-flight", "lru")


class CacheView:
    """capacity_bytes is the size of a worker's cache, which only lru needs."""

    def __init__(
        self, worker_ids: Iterable[str], speculation: str, capacity_bytes: int = 0, feed: ObservedIndex | None = None
    ) -> None:
        ids = list(worker_ids)
        self.speculation = speculation
        self.feed = feed
        self._assumed: NoIndex
        if speculation == "none":
            self._assumed = NoIndex()
        elif speculation == "in-flight":
            self._assumed = InFlightIndex(ids, self.generation)
        elif feed is None:
            self._assumed = PrefixIndex(ids, capacity_bytes)
        else:
            # An assumption that outlives its request would hide every
            # eviction the feed reports.
            raise ValueError("speculation lru cannot be combined with a feed")
        self._prompt_bytes = dict.fromkeys(ids, 0)
        self._matched_bytes = dict.fromkeys(ids, 0)

    def match(self, worker_id: str, epoch: int, prompt: Prompt) -> int:
        """How many leading bytes of the prompt the worker probably has cached.
        epoch is the worker's count of health changes."""
        assumed = self._assumed.match(worker_id, epoch, prompt)
        return assumed if self.feed is None else max(assumed, self.feed.match(worker_id, prompt))

    def generation(self, worker_id: str) -> int:
        """Which engine process the worker is on, as far as the feed can tell.
        Read it when recording a prompt and pass it to release()."""
        return 0 if self.feed is None else self.feed.generation(worker_id)

    def record(self, worker_id: str, prompt: Prompt, matched_bytes: int) -> None:
        """Notes that the prompt is being sent to this worker. matched_bytes is
        what match() said, kept as a running total to check against vLLM."""
        self._prompt_bytes[worker_id] += prompt.size
        self._matched_bytes[worker_id] += matched_bytes
        self._assumed.record(worker_id, prompt)

    def release(self, worker_id: str, prompt: Prompt, generation: int = 0) -> None:
        """The request that record() was called for is done. Never raises."""
        self._assumed.release(worker_id, prompt, generation)

    def snapshot(self, worker_id: str) -> dict[str, int]:
        return {
            "prompt_bytes": self._prompt_bytes[worker_id],
            "matched_bytes": self._matched_bytes[worker_id],
            "indexed_blocks": self._assumed.size(worker_id),
        }
