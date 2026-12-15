from __future__ import annotations

from collections import Counter

import httpx
import pytest

from gateway.proxy import Outcome, RequestState, Worker
from gateway.registry import Registry
from gateway.router import POLICIES, Router

SCOPE: dict = {}


def fleet(policy: str, *ids: str, up: tuple[str, ...] | None = None) -> Router:
    reg = Registry([Worker(i, httpx.URL(f"http://127.0.0.1:{8000 + n}")) for n, i in enumerate(ids)])
    for i in ids if up is None else up:
        reg.record_probe(i, True, "test")
    return Router(reg, policy)


def pick_id(router: Router) -> str | None:
    selection = router.pick(SCOPE, b"")
    return selection.worker.id if selection else None


def finish(router: Router, worker_id: str) -> None:
    """What the proxy does when a request on this worker ends."""
    w = next(s.worker for s in router.registry.states if s.worker.id == worker_id)
    rs = RequestState(id="r", method="POST", path="/v1/completions", start=0, worker=w, outcome=Outcome.OK)
    router.release(rs)
    router.record(rs)


def in_flight(router: Router) -> dict[str, int]:
    return {s.worker.id: s.in_flight for s in router.registry.states}


def test_unknown_policy_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown policy"):
        fleet("random", "a")


def test_round_robin_cycles() -> None:
    r = fleet("round-robin", "a", "b", "c")
    assert [pick_id(r) for _ in range(6)] == ["a", "b", "c", "a", "b", "c"]
    assert in_flight(r) == {"a": 2, "b": 2, "c": 2}


def test_round_robin_skips_down_worker_and_resumes() -> None:
    r = fleet("round-robin", "a", "b", "c", up=("a", "c"))
    assert [pick_id(r) for _ in range(4)] == ["a", "c", "a", "c"]
    r.registry.record_probe("b", True, "back")
    # After "c" comes "a", then "b" is in the rotation again.
    assert [pick_id(r) for _ in range(3)] == ["a", "b", "c"]


def test_least_request_picks_least_busy() -> None:
    r = fleet("least-request", "a", "b", "c")
    for _ in range(3):
        r.registry.reserve(r.registry.states[0])
    r.registry.reserve(r.registry.states[2])
    assert pick_id(r) == "b"


def test_least_request_ties_rotate() -> None:
    """At concurrency 1 every worker is idle at each pick: requests must still
    alternate rather than all go to the first worker."""
    r = fleet("least-request", "a", "b")
    seen = []
    for _ in range(4):
        seen.append(pick_id(r))
        finish(r, seen[-1])
    assert seen == ["a", "b", "a", "b"]
    assert in_flight(r) == {"a": 0, "b": 0}


def test_least_request_burst_splits_evenly() -> None:
    """Each pick sees the reservations of the picks before it."""
    r = fleet("least-request", "a", "b")
    assert Counter(pick_id(r) for _ in range(10)) == {"a": 5, "b": 5}


@pytest.mark.parametrize("policy", POLICIES)
def test_no_eligible_worker(policy: str) -> None:
    r = fleet(policy, "a", "b", up=())
    assert pick_id(r) is None
    assert in_flight(r) == {"a": 0, "b": 0}


@pytest.mark.parametrize("policy", POLICIES)
def test_never_picks_down_worker(policy: str) -> None:
    r = fleet(policy, "a", "b", up=("b",))
    assert {pick_id(r) for _ in range(5)} == {"b"}


def test_policy_that_raises_reserves_nothing() -> None:
    r = fleet("round-robin", "a")

    def broken(candidates, body):
        raise RuntimeError("bug in policy")

    r._policy = broken
    with pytest.raises(RuntimeError):
        r.pick(SCOPE, b"")
    assert in_flight(r) == {"a": 0}


def test_finished_request_frees_its_slot_and_counts_its_outcome() -> None:
    r = fleet("round-robin", "a")
    pick_id(r)
    finish(r, "a")
    assert in_flight(r) == {"a": 0}
    assert r.registry.states[0].outcomes == {"ok": 1}
