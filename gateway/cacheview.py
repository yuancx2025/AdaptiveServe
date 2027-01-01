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
        elif speculation != "lru":
            raise ValueError(f"unknown speculation {speculation!r} (choose from {', '.join(SPECULATIONS)})")
        elif feed is not None:
            # An assumption that outlives its request would hide every
            # eviction the feed reports.
            raise ValueError("speculation lru cannot be combined with a feed")
        else:
            self._assumed = PrefixIndex(ids, capacity_bytes)
        self.name = f"{'none' if feed is None else 'events'}/{speculation}"  # as --index-shadow spells it
        self._prompt_bytes = dict.fromkeys(ids, 0)
        self._matched_bytes = dict.fromkeys(ids, 0)

    def match(self, worker_id: str, epoch: int, prompt: Prompt) -> int:
        """How many leading bytes of the prompt the worker probably has cached.
        epoch is the worker's count of health changes."""
        if self.feed is None:
            return self._assumed.match(worker_id, epoch, prompt)
        if not prompt.by_text:
            return 0
        return max(self._assumed.match(worker_id, epoch, prompt), self.feed.match(worker_id, prompt))

    def generation(self, worker_id: str) -> int:
        """Which engine process the worker is on, as far as this view can tell."""
        return 0 if self.feed is None else self.feed.generation(worker_id)

    def record(self, worker_id: str, prompt: Prompt, matched_bytes: int) -> None:
        """Notes that the prompt is being sent to this worker. matched_bytes is
        what match() said, kept as a running total to check against vLLM."""
        self._prompt_bytes[worker_id] += prompt.size
        self._matched_bytes[worker_id] += matched_bytes
        if self._assumes(prompt):
            self._assumed.record(worker_id, prompt, matched_bytes)

    def _assumes(self, prompt: Prompt) -> bool:
        """With a feed, a prompt that its text does not identify says nothing
        about others with the same text. Without one it counts like any other,
        as it did before there were feeds (docs/decisions/0006)."""
        return self.feed is None or prompt.by_text

    def release(self, worker_id: str, prompt: Prompt, generation: int = 0) -> None:
        """The request that record() was called for is done. generation is the
        feed's at that time; a view without a feed knows only one. Never raises."""
        if self._assumes(prompt):
            self._assumed.release(worker_id, prompt, 0 if self.feed is None else generation)

    def snapshot(self, worker_id: str) -> dict[str, int]:
        return {
            "prompt_bytes": self._prompt_bytes[worker_id],
            "matched_bytes": self._matched_bytes[worker_id],
            "indexed_blocks": self._assumed.size(worker_id),
        }
