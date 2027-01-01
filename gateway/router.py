"""Worker selection: round robin, least-request, prefix-aware and cost-aware routing.

A policy is a pure function. It gets the eligible (up) workers, rotated so
the worker after the last pick comes first, each with how much of the prompt
it probably has cached, plus the prompt itself. It returns one of them and,
if the policy can decide in more than one way, why.

The Router does the rest. It builds the candidate list, notes the pick in the
cache view and reserves the chosen worker as its last step, so a policy
that raises leaves nothing reserved (the proxy turns the exception into a
503). The proxy calls release() when the worker is done with the request, and
record() once the request has ended (docs/decisions/0005-routing-state.md).

With a prefix index, every policy has it consulted and updated, even those
that ignore it. The cost per request is then the same under each policy, and
the index can be checked against vLLM under each of them. The same goes for
the work ledger: every pick reserves its estimated work (gateway.cost), and
release() frees exactly that, whichever policy chose the worker.

Shadow views see every pick too, but only to log what they would have said.
That compares index settings on the same requests at the same moments.
"""

from __future__ import annotations

import hashlib
import logging
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from functools import partial
from typing import Any

from gateway.admission import admit
from gateway.cacheview import CacheView
from gateway.cost import NO_WORK, CostModel
from gateway.kvindex import BLOCK_BYTES, Prompt, read_prompt
from gateway.proxy import (
    Outcome,
    Rejected,
    RequestState,
    RouteCandidateEvidence,
    RouteEvidence,
    Scope,
    Selection,
    Worker,
)
from gateway.registry import Health, Registry, WorkerState


class Reason(StrEnum):
    AFFINITY = "affinity"  # sent to where its prefix probably is
    LOAD = "load"  # its prefix is somewhere, but that worker is too busy
    NO_MATCH = "no_match"  # no worker has enough of its prefix
    # Not the policy's reasons, so any policy can have them:
    SPILL = "spill"  # the policy's choice was full, and the least busy worker was quiet enough to take it
    RETRY = "retry"  # the worker chosen first failed, and the policy had to choose without it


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


def cost_aware(candidates: Sequence[Candidate], prompt: Prompt, model: CostModel = CostModel()) -> Choice:
    """Least estimated work: the work already reserved on a worker (scaled by
    the queue weight) plus this prompt's prefill there after its cached
    prefix. No thresholds: a short match saves little prefill, so it barely
    moves the score."""
    scores = [
        model.score(c.state.reserved_prefill_tokens, c.state.reserved_decode_tokens, prompt, c.matched_bytes).total
        for c in candidates
    ]
    # min() keeps the first of equal scores, so a tie goes to the next in turn.
    chosen = candidates[min(range(len(candidates)), key=scores.__getitem__)]
    longest = max(c.matched_bytes for c in candidates)
    if longest == 0:
        return chosen, Reason.NO_MATCH
    if chosen.matched_bytes < longest:
        return chosen, Reason.LOAD  # a worker had more cached but more work queued
    return chosen, Reason.AFFINITY


POLICIES: dict[str, Policy] = {
    "round-robin": round_robin,
    "least-request": least_request,
    "prefix-aware": prefix_aware,
    "prefix-hash": prefix_hash,
    "cost-aware": cost_aware,
}
NEEDS_INDEX = {"prefix-aware", "prefix-hash", "cost-aware"}
USES_AFFINITY = {"prefix-aware", "prefix-hash"}  # which policies take Affinity, and which take CostModel
USES_COST = {"cost-aware"}


class Router:
    """A Picker backed by the registry. Must stay synchronous: no await may
    sit between choosing a worker and reserving it."""

    def __init__(
        self,
        registry: Registry,
        policy: str,
        index: CacheView | None = None,
        affinity: Affinity | None = None,
        cost: CostModel | None = None,
        shadows: Sequence[CacheView] = (),
        log: logging.Logger | None = None,
        *,
        benchmark_diagnostics: bool = False,
        max_in_flight: int = 0,
    ) -> None:
        if policy not in POLICIES:
            raise ValueError(f"unknown policy {policy!r} (choose from {', '.join(POLICIES)})")
        if policy in NEEDS_INDEX and index is None:
            raise ValueError(f"policy {policy!r} needs a prefix index")
        if benchmark_diagnostics and (index is None or len(registry.states) != 2):
            raise ValueError("benchmark diagnostics require an index and exactly two configured workers")
        if max_in_flight < 0:
            raise ValueError(f"max in flight must not be negative, got {max_in_flight}")
        self.max_in_flight = max_in_flight  # per worker; 0 = no limit
        self.rejected = 0
        self.benchmark_diagnostics = benchmark_diagnostics
        self._diagnostic_min_match = (affinity or Affinity()).min_match_bytes
        self.registry = registry
        self.name = policy
        self.index = index
        self.shadows = list(shadows)
        self.log = log or logging.getLogger("gateway.router")
        feeds = [v.feed for v in self._views() if v.feed is not None]
        if any(f is not feeds[0] for f in feeds):
            raise ValueError("all views must share one feed")  # a Selection has room for one generation
        self.feed = feeds[0] if feeds else None
        # Every policy keeps the work ledger, so every policy has a cost model
        # (for its bytes per token and default output). Only cost-aware scores with it.
        self.cost = cost or CostModel()
        self.affinity = (affinity or Affinity()) if policy in USES_AFFINITY else None
        self._policy = POLICIES[policy]
        if self.affinity is not None:
            self._policy = partial(self._policy, affinity=self.affinity)
        elif policy in USES_COST:
            self._policy = partial(self._policy, model=self.cost)
        self._last = -1  # index in registry.states of the last worker picked
        self._reasons = {s.worker.id: Counter[str]() for s in registry.states}

    def _views(self) -> list[CacheView]:
        return [*([] if self.index is None else [self.index]), *self.shadows]

    def pick(self, scope: Scope, body: bytes, exclude: Collection[str] = frozenset()) -> Selection | Rejected | None:
        states = self.registry.states
        n = len(states)
        rotated = (states[(self._last + 1 + i) % n] for i in range(n))
        up = [s for s in rotated if s.health is Health.UP and s.worker.id not in exclude]
        if not up:
            return None
        if self.max_in_flight and all(s.in_flight >= self.max_in_flight for s in up):
            # Whatever the policy says. Not reading the prompt first makes a
            # rejection cheapest when there are the most of them.
            return self._reject()
        # Without an index the prompt is still read, for its size and
        # max_tokens (the work estimate), but not cut into block keys.
        indexed = bool(self._views())
        prompt = read_prompt(scope.get("path", ""), body, index=indexed, text=self.feed is not None)
        if self.index is None:
            candidates = [Candidate(s) for s in up]
        else:
            candidates = [Candidate(s, self.index.match(s.worker.id, s.transitions, prompt)) for s in up]
        if (choice := self._choose(candidates, prompt)) is None:
            return self._reject()
        chosen, reason = choice
        if exclude:
            reason = Reason.RETRY  # with one worker left, the policy's own reason would say nothing
        ws = chosen.state
        work = self.cost.estimate(prompt, chosen.matched_bytes)
        selection = Selection(ws.worker, ws.in_flight, route_reason=reason, work=work)
        if self.benchmark_diagnostics:
            # Same-state pure shadow choices; don't touch the index, last
            # selection, counters, or reservations. Fixed at <=2 candidates.
            def shadow(gap: int) -> str:
                settings = Affinity(gap, self._diagnostic_min_match)
                return prefix_aware(candidates, prompt, settings)[0].state.worker.id

            evidence = RouteEvidence(
                tuple(
                    RouteCandidateEvidence(
                        c.state.worker.id,
                        c.matched_bytes,
                        c.state.in_flight,
                        c.state.reserved_prefill_tokens,
                        c.state.reserved_decode_tokens,
                        self.cost.score(
                            c.state.reserved_prefill_tokens, c.state.reserved_decode_tokens, prompt, c.matched_bytes
                        ).queue,
                    )
                    for c in candidates
                ),
                shadow(1_000_000),
                shadow(8),
                least_request(candidates, prompt)[0].state.worker.id,
            )
            selection = replace(selection, route_evidence=evidence)
        if self.name in USES_COST:
            score = self.cost.score(ws.reserved_prefill_tokens, ws.reserved_decode_tokens, prompt, chosen.matched_bytes)
            selection = replace(selection, score=score)
        if self.index is not None:
            selection = replace(selection, prompt_bytes=prompt.size, prefix_matched_bytes=chosen.matched_bytes)
        if indexed:
            selection = replace(
                selection,
                prompt=replace(prompt, text=b"") if prompt.text else prompt,
                generation=0 if self.feed is None else self.feed.generation(ws.worker.id),
            )
        if reason is not None:
            self._reasons[ws.worker.id][reason] += 1
        self._last = states.index(ws)
        # What follows is undone by release(), which runs only if this returns.
        # So it comes last, where nothing after it can fail.
        if self.shadows:
            selection = replace(selection, shadow=self._consult_shadows(candidates, prompt, ws))
        if self.index is not None:
            self.index.record(ws.worker.id, prompt, chosen.matched_bytes)
        self.registry.reserve(ws, work)
        return selection

    def _choose(self, candidates: Sequence[Candidate], prompt: Prompt) -> Choice | None:
        """The policy's choice, or the worker that takes the request because
        that one is full. None if the request must be rejected."""
        chosen, reason = self._policy(candidates, prompt)
        if self.max_in_flight:
            admitted = admit(candidates.index(chosen), [c.state.in_flight for c in candidates], self.max_in_flight)
            if admitted is None:
                return None
            if candidates[admitted] is not chosen:
                return candidates[admitted], Reason.SPILL
        return chosen, reason

    def _reject(self) -> Rejected:
        self.rejected += 1
        return Rejected()

    def _consult_shadows(
        self, candidates: Sequence[Candidate], prompt: Prompt, chosen: WorkerState
    ) -> dict[str, dict[str, Any]]:
        """Asks each shadow view what the routing view was asked, under the
        same limit, and records the prompt where it really goes."""
        said = {}
        for view in list(self.shadows):
            try:
                seen = [
                    Candidate(c.state, view.match(c.state.worker.id, c.state.transitions, prompt)) for c in candidates
                ]
                would = self._choose(seen, prompt)
                matched = next(c.matched_bytes for c in seen if c.state is chosen)
                view.record(chosen.worker.id, prompt, matched)
                said[view.name] = {"matched_bytes": matched, "worker": would[0].state.worker.id if would else None}
            except Exception as e:
                self._drop_shadow(view, e)
        return said

    def _drop_shadow(self, view: CacheView, error: Exception) -> None:
        """A shadow is only there to be logged. One that fails is switched off,
        so that it never costs a request. Only the kind of error is logged: its
        text could quote a block key."""
        self.shadows.remove(view)
        fields = {"view": view.name, "error": type(error).__name__}
        self.log.error("shadow view failed, switching it off", extra={"fields": fields})

    def release(self, rs: RequestState) -> None:
        if rs.worker is not None:
            # The work reserved and the prompt recorded travel with the
            # request, so the release undoes exactly those; no second copy is
            # kept here to drift from them.
            work = rs.selection.work if rs.selection is not None and rs.selection.work is not None else NO_WORK
            self.registry.release(rs.worker.id, work)
            if rs.selection is None or rs.selection.prompt is None:
                return
            prompt, generation = rs.selection.prompt, rs.selection.generation
            if self.index is not None:
                self.index.release(rs.worker.id, prompt, generation)
            for view in list(self.shadows):
                try:
                    view.release(rs.worker.id, prompt, generation)
                except Exception as e:
                    self._drop_shadow(view, e)

    def record(self, rs: RequestState, outcome: Outcome | None = None) -> None:
        if rs.worker is not None:
            self.registry.record_outcome(rs.worker.id, outcome or rs.outcome)

    def refused(self, worker: Worker) -> None:
        self.registry.record_refused(worker.id)

    def snapshot(self) -> dict[str, Any]:
        """What /debug/workers shows."""
        workers = self.registry.snapshot()
        if self.index is not None:
            for w in workers:
                w["prefix"] = {**self.index.snapshot(w["id"]), "reasons": dict(self._reasons[w["id"]])}
        for w in workers:
            if self.shadows:
                w["shadow"] = {view.name: view.snapshot(w["id"]) for view in self.shadows}
            if self.feed is not None:
                w["feed"] = self.feed.snapshot(w["id"])
        config = self.config()
        if self.max_in_flight:
            config["admission"]["rejected"] = self.rejected
        return {"policy": self.name, **config, "workers": workers}

    def config(self) -> dict[str, Any]:
        """The routing settings that apply to this policy, for the startup
        log and /debug/workers: prefix policies show `affinity`, cost-aware
        shows its whole `cost` model, and the rest the two settings of the
        work estimate that their ledger uses. A gateway with a prefix index
        also shows how the `index` works, whatever the policy, and one with a
        limit its `admission`."""
        config: dict[str, Any] = {}
        if self.index is not None:
            feed = "none" if self.index.feed is None else "events"
            config["index"] = {"feed": feed, "speculation": self.index.speculation}
        if self.shadows:
            config["shadows"] = [view.name for view in self.shadows]
        if self.max_in_flight:
            config["admission"] = {"max_in_flight": self.max_in_flight}
        if self.name in USES_COST:
            config["cost"] = asdict(self.cost)
            return config
        if self.affinity is not None:
            config["affinity"] = asdict(self.affinity)
        config["work_estimate"] = {
            "bytes_per_token": self.cost.bytes_per_token,
            "default_output_tokens": self.cost.default_output_tokens,
        }
        return config
