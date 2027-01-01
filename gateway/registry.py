"""What the gateway knows about each worker: its health, as seen by the health
monitor, and the requests the gateway has sent it and not yet finished.

The registry is the only place this state changes. Everything runs on the
gateway's one event loop and nothing here awaits, so a check followed by a
change (the router selecting a worker, then reserving it) cannot interleave
with another request. That is why there is no lock
(docs/decisions/0005-routing-state.md).
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from time import time
from typing import Any

from gateway.cost import NO_WORK, Work
from gateway.proxy import Outcome, Worker


class Health(StrEnum):
    UNKNOWN = "unknown"  # not probed yet; not eligible
    UP = "up"
    DOWN = "down"


@dataclass(eq=False)  # compared by identity: two states are never "equal"
class WorkerState:
    worker: Worker
    health: Health = Health.UNKNOWN
    # Requests the gateway sent to this worker and has not finished. Not the
    # number the GPU is running: vLLM may be queueing some of them.
    in_flight: int = 0
    # The estimated work of those requests (gateway.cost.Work), summed.
    reserved_prefill_tokens: int = 0
    reserved_decode_tokens: int = 0
    consecutive_failures: int = 0
    last_probe_at: float | None = None  # Unix seconds, like the route samples
    last_transition_at: float | None = None
    # Health changes so far. A change during a benchmark run invalidates it.
    transitions: int = 0
    # Finished requests by Outcome.
    outcomes: Counter[str] = field(default_factory=Counter)


class Registry:
    def __init__(self, workers: Sequence[Worker], fail_threshold: int = 2, log: logging.Logger | None = None) -> None:
        if not workers:
            raise ValueError("at least one worker is required")
        if fail_threshold < 1:
            raise ValueError(f"fail threshold must be at least 1, got {fail_threshold}")
        for what, keys in (
            ("worker ID", [w.id for w in workers]),
            ("worker URL", [str(w.url).rstrip("/") for w in workers]),
        ):
            dups = sorted({k for k in keys if keys.count(k) > 1})
            if dups:
                raise ValueError(f"duplicate {what}: {', '.join(dups)}")
        self.states = tuple(WorkerState(w) for w in workers)  # in configured order
        self.fail_threshold = fail_threshold
        self.log = log or logging.getLogger("gateway.registry")
        self._by_id = {s.worker.id: s for s in self.states}
        # Errors that release() logged and repaired. The repair leaves no other trace.
        self.ledger_corrections = 0

    def reserve(self, ws: WorkerState, work: Work = NO_WORK) -> None:
        ws.in_flight += 1
        ws.reserved_prefill_tokens += work.prefill_tokens
        ws.reserved_decode_tokens += work.decode_tokens

    def release(self, worker_id: str, work: Work = NO_WORK) -> None:
        """Ends one reservation of `work`, which must be what reserve() was
        given. Never raises: an exception here would cut off a response that
        the worker completed, or replace the request's own error. A release
        that matches no reservation is a bug, so it is logged and every count
        stays at zero, each on its own."""
        ws = self._by_id.get(worker_id)
        if ws is None:
            self.ledger_corrections += 1
            self.log.error("release for an unknown worker", extra={"fields": {"worker": worker_id}})
            return
        if ws.in_flight == 0:
            self.ledger_corrections += 1
            self.log.error("release without a reservation", extra={"fields": {"worker": worker_id}})
            return
        ws.in_flight -= 1
        prefill = ws.reserved_prefill_tokens - work.prefill_tokens
        decode = ws.reserved_decode_tokens - work.decode_tokens
        if prefill < 0 or decode < 0:
            self.ledger_corrections += 1
            self.log.error(
                "release of more work than reserved",
                extra={"fields": {"worker": worker_id, "prefill_tokens": prefill, "decode_tokens": decode}},
            )
        ws.reserved_prefill_tokens = max(prefill, 0)
        ws.reserved_decode_tokens = max(decode, 0)
        if ws.in_flight == 0 and (ws.reserved_prefill_tokens or ws.reserved_decode_tokens):
            # Nothing is reserved, so no work can be: some release freed less
            # than its reservation. Log it and start clean rather than skew
            # every later routing decision.
            self.ledger_corrections += 1
            self.log.error(
                "work left reserved with nothing in flight",
                extra={
                    "fields": {
                        "worker": worker_id,
                        "prefill_tokens": ws.reserved_prefill_tokens,
                        "decode_tokens": ws.reserved_decode_tokens,
                    }
                },
            )
            ws.reserved_prefill_tokens = ws.reserved_decode_tokens = 0

    def record_outcome(self, worker_id: str, outcome: Outcome | None) -> None:
        """Counts one finished request. Never raises: it runs in the proxy's
        finally block."""
        ws = self._by_id.get(worker_id)
        if ws is None:
            self.log.error("outcome for an unknown worker", extra={"fields": {"worker": worker_id}})
            return
        ws.outcomes[str(outcome) if outcome is not None else "unset"] += 1

    def record_probe(self, worker_id: str, ok: bool, reason: str) -> None:
        """Applies one health probe result. An up worker goes down only after
        fail_threshold failures in a row: vLLM answers /health on the same
        event loop that streams every response, so one slow probe under load
        says little. An unknown or down worker needs one success to be up."""
        ws = self._by_id[worker_id]
        before = ws.health
        ws.last_probe_at = time()
        if ok:
            ws.consecutive_failures = 0
            ws.health = Health.UP
        else:
            ws.consecutive_failures += 1
            if before is not Health.UP or ws.consecutive_failures >= self.fail_threshold:
                ws.health = Health.DOWN
        if ws.health is not before:
            self._health_changed(ws, before, ws.last_probe_at, reason)
        elif not ok and ws.health is Health.UP:
            fields = {"worker": worker_id, "reason": reason, "consecutive_failures": ws.consecutive_failures}
            self.log.warning("worker probe failed", extra={"fields": fields})

    def record_refused(self, worker_id: str) -> None:
        """A request found nothing listening at the worker. Unlike a slow
        probe that is not ambiguous, so an up worker goes down at once. Waiting
        for the probes would do harm: a dead worker finishes its requests
        fastest, so it looks the least busy and least-request keeps choosing
        it. One good probe brings it back. Never raises: it runs inside a
        request."""
        ws = self._by_id.get(worker_id)
        if ws is None:
            self.log.error("connection refused by an unknown worker", extra={"fields": {"worker": worker_id}})
        elif ws.health is Health.UP:
            ws.health = Health.DOWN
            self._health_changed(ws, Health.UP, time(), "refused")

    def _health_changed(self, ws: WorkerState, before: Health, at: float, reason: str) -> None:
        """Counts and logs a change. An lru prefix index sees the new count and
        forgets the worker's cache, which a restart would have emptied."""
        ws.transitions += 1
        ws.last_transition_at = at
        fields = {
            "worker": ws.worker.id,
            "reason": reason,
            "consecutive_failures": ws.consecutive_failures,
            "from": str(before),
            "to": str(ws.health),
            # Not rounded, unlike the line's own time: a refusal comes less than a millisecond after its pick.
            "changed_at": at,
        }
        level = logging.WARNING if ws.health is Health.DOWN else logging.INFO
        self.log.log(level, "worker health changed", extra={"fields": fields})

    def snapshot(self) -> list[dict[str, Any]]:
        return [
            {
                "id": s.worker.id,
                "url": str(s.worker.url),
                "health": str(s.health),
                "in_flight": s.in_flight,
                "reserved_prefill_tokens": s.reserved_prefill_tokens,
                "reserved_decode_tokens": s.reserved_decode_tokens,
                "consecutive_failures": s.consecutive_failures,
                "transitions": s.transitions,
                "last_probe_at": s.last_probe_at,
                "last_transition_at": s.last_transition_at,
                "outcomes": dict(s.outcomes),
            }
            for s in self.states
        ]
