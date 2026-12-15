"""Worker selection: round robin and least-request (Week 2).

A policy is a pure function. It gets the eligible (up) workers, rotated so
the worker after the last pick comes first, plus the request body (unused
until prefix-aware routing in Week 3), and returns one of them or None.

The Router does the rest. It builds the candidate list, records the pick and
reserves the chosen worker as its last step, so a policy that raises leaves
nothing reserved (the proxy turns the exception into a 503). The proxy calls
release() when the worker is done with the request, and record() once the
request has ended (docs/decisions/0005-routing-state.md).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from gateway.proxy import RequestState, Scope, Selection
from gateway.registry import Health, Registry, WorkerState

Policy = Callable[[Sequence[WorkerState], bytes], WorkerState | None]


def round_robin(candidates: Sequence[WorkerState], body: bytes) -> WorkerState | None:
    return candidates[0] if candidates else None


def least_request(candidates: Sequence[WorkerState], body: bytes) -> WorkerState | None:
    # min() keeps the first of equal minimums. The candidates are rotated, so
    # a tie goes to the next worker in turn, not always to the first one
    # configured (which would send every request to it at concurrency 1).
    return min(candidates, key=lambda s: s.in_flight, default=None)


POLICIES: dict[str, Policy] = {"round-robin": round_robin, "least-request": least_request}


class Router:
    """A Picker backed by the registry. Must stay synchronous: no await may
    sit between choosing a worker and reserving it."""

    def __init__(self, registry: Registry, policy: str) -> None:
        if policy not in POLICIES:
            raise ValueError(f"unknown policy {policy!r} (choose from {', '.join(POLICIES)})")
        self.registry = registry
        self.name = policy
        self._policy = POLICIES[policy]
        self._last = -1  # index in registry.states of the last worker picked

    def pick(self, scope: Scope, body: bytes) -> Selection | None:
        states = self.registry.states
        n = len(states)
        rotated = (states[(self._last + 1 + i) % n] for i in range(n))
        candidates = [s for s in rotated if s.health is Health.UP]
        chosen = self._policy(candidates, body)
        if chosen is None:
            return None
        selection = Selection(chosen.worker, chosen.in_flight)
        self._last = states.index(chosen)
        self.registry.reserve(chosen)  # last: nothing after it can fail
        return selection

    def release(self, rs: RequestState) -> None:
        if rs.worker is not None:
            self.registry.release(rs.worker.id)

    def record(self, rs: RequestState) -> None:
        if rs.worker is not None:
            self.registry.record_outcome(rs.worker.id, rs.outcome)
