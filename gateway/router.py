"""Worker selection: round robin, least-request, and prefix-aware routing.

A policy is a pure function. It gets the eligible (up) workers, rotated so
the worker after the last pick comes first, each with how much of the prompt
it probably has cached, plus the prompt itself. It returns one of them and,
if the policy can decide in more than one way, why.

The Router does the rest. It builds the candidate list, notes the pick in the
prefix index and reserves the chosen worker as its last step, so a policy
that raises leaves nothing reserved (the proxy turns the exception into a
503). The proxy calls release() when the worker is done with the request, and
record() once the request has ended (docs/decisions/0005-routing-state.md).

With a prefix index, every policy has it consulted and updated, even those
that ignore it. The cost per request is then the same under each policy, and
the index can be checked against vLLM under each of them.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import partial
from typing import Any

from gateway.kvindex import BLOCK_BYTES, PrefixIndex, Prompt, read_prompt
from gateway.proxy import RequestState, Scope, Selection
from gateway.registry import Health, Registry, WorkerState


class Reason(StrEnum):
    AFFINITY = "affinity"  # sent to where its prefix probably is
    LOAD = "load"  # its prefix is somewhere, but that worker is too busy
    NO_MATCH = "no_match"  # no worker has enough of its prefix


@dataclass(frozen=True)
class Candidate:
    state: WorkerState
    matched_bytes: int = 0  # leading part of the prompt probably cached there


@dataclass(frozen=True)
class Affinity:
    """When prefix-aware routing follows the cache."""

    # Go elsewhere when the matching worker has this many more requests in
    # flight than the least busy one.
    load_gap: int = 8
    # A shorter match saves too little prefill to be worth steering for.
    min_match_bytes: int = 1024

    def __post_init__(self) -> None:
        if self.load_gap < 1 or self.min_match_bytes < 1:
            raise ValueError("affinity load gap and minimum match must be at least 1")


Choice = tuple[Candidate, Reason | None]
Policy = Callable[[Sequence[Candidate], Prompt], Choice]  # at least one candidate


def round_robin(candidates: Sequence[Candidate], prompt: Prompt) -> Choice:
    return candidates[0], None


def least_request(candidates: Sequence[Candidate], prompt: Prompt) -> Choice:
    # min() keeps the first of equal minimums. The candidates are rotated, so
    # a tie goes to the next worker in turn, not always to the first one
    # configured (which would send every request to it at concurrency 1).
    return min(candidates, key=lambda c: c.state.in_flight), None


def prefix_aware(candidates: Sequence[Candidate], prompt: Prompt, affinity: Affinity = Affinity()) -> Choice:
    """Longest cached prefix first, unless that worker is too busy."""
    idlest, _ = least_request(candidates, prompt)
    # Equal matches go to the less busy worker, then to the next in turn.
    best = max(candidates, key=lambda c: (c.matched_bytes, -c.state.in_flight))
    if best.matched_bytes < affinity.min_match_bytes:
        return idlest, Reason.NO_MATCH
    if best.state.in_flight - idlest.state.in_flight >= affinity.load_gap:
        return idlest, Reason.LOAD
    return best, Reason.AFFINITY


def prefix_hash(candidates: Sequence[Candidate], prompt: Prompt, affinity: Affinity = Affinity()) -> Choice:
    """A baseline without memory or load: prompts with the same beginning
    always go to the same worker. Rendezvous hashing: each worker scores the
    beginning and the highest wins, so losing a worker moves only its share."""
    n = -(-affinity.min_match_bytes // BLOCK_BYTES)  # rounded up
    if len(prompt.blocks) < n:
        return least_request(candidates, prompt)[0], Reason.NO_MATCH
    key = prompt.blocks[n - 1]
    best = max(candidates, key=lambda c: hashlib.blake2b(key + c.state.worker.id.encode(), digest_size=8).digest())
    return best, Reason.AFFINITY


POLICIES: dict[str, Policy] = {
    "round-robin": round_robin,
    "least-request": least_request,
    "prefix-aware": prefix_aware,
    "prefix-hash": prefix_hash,
}
NEEDS_INDEX = {"prefix-aware", "prefix-hash"}


class Router:
    """A Picker backed by the registry. Must stay synchronous: no await may
    sit between choosing a worker and reserving it."""

    def __init__(
        self, registry: Registry, policy: str, index: PrefixIndex | None = None, affinity: Affinity | None = None
    ) -> None:
        if policy not in POLICIES:
            raise ValueError(f"unknown policy {policy!r} (choose from {', '.join(POLICIES)})")
        if policy in NEEDS_INDEX and index is None:
            raise ValueError(f"policy {policy!r} needs a prefix index")
        self.registry = registry
        self.name = policy
        self.index = index
        self._policy = POLICIES[policy]
        if policy in NEEDS_INDEX:
            self._policy = partial(self._policy, affinity=affinity or Affinity())
        self._last = -1  # index in registry.states of the last worker picked
        self._reasons = {s.worker.id: Counter[str]() for s in registry.states}

    def pick(self, scope: Scope, body: bytes) -> Selection | None:
        states = self.registry.states
        n = len(states)
        rotated = (states[(self._last + 1 + i) % n] for i in range(n))
        up = [s for s in rotated if s.health is Health.UP]
        if not up:
            return None
        if self.index is None:
            prompt = Prompt()
            candidates = [Candidate(s) for s in up]
        else:
            prompt = read_prompt(scope.get("path", ""), body)
            candidates = [Candidate(s, self.index.match(s.worker.id, s.transitions, prompt)) for s in up]
        chosen, reason = self._policy(candidates, prompt)
        worker = chosen.state.worker
        selection = Selection(worker, chosen.state.in_flight, route_reason=reason)
        if self.index is not None:
            self.index.record(worker.id, prompt, chosen.matched_bytes)
            selection = replace(selection, prompt_bytes=prompt.size, prefix_matched_bytes=chosen.matched_bytes)
        if reason is not None:
            self._reasons[worker.id][reason] += 1
        self._last = states.index(chosen.state)
        self.registry.reserve(chosen.state)  # last: nothing after it can fail
        return selection

    def release(self, rs: RequestState) -> None:
        if rs.worker is not None:
            self.registry.release(rs.worker.id)

    def record(self, rs: RequestState) -> None:
        if rs.worker is not None:
            self.registry.record_outcome(rs.worker.id, rs.outcome)

    def snapshot(self) -> dict[str, Any]:
        """What /debug/workers shows."""
        workers = self.registry.snapshot()
        if self.index is not None:
            for w in workers:
                w["prefix"] = {**self.index.snapshot(w["id"]), "reasons": dict(self._reasons[w["id"]])}
        return {"policy": self.name, "workers": workers}
