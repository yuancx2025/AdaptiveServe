from __future__ import annotations

import json
from collections import Counter

import httpx
import pytest

from gateway.kvindex import BLOCK_BYTES, PrefixIndex, read_prompt
from gateway.proxy import Outcome, RequestState, Selection, Worker
from gateway.registry import Registry
from gateway.router import NEEDS_INDEX, POLICIES, Affinity, Router

SCOPE: dict = {"path": "/v1/completions"}


def fleet(policy: str, *ids: str, up: tuple[str, ...] | None = None, affinity: Affinity | None = None) -> Router:
    reg = Registry([Worker(i, httpx.URL(f"http://127.0.0.1:{8000 + n}")) for n, i in enumerate(ids)])
    for i in ids if up is None else up:
        reg.record_probe(i, True, "test")
    return Router(reg, policy, PrefixIndex(ids, 1000 * BLOCK_BYTES), affinity)


def body(blocks: str) -> bytes:
    """A request whose prompt is one full index block per letter."""
    return json.dumps({"prompt": "".join(b * BLOCK_BYTES for b in blocks) + "end"}).encode()


def pick(router: Router, blocks: str) -> Selection:
    selection = router.pick(SCOPE, body(blocks))
    assert selection is not None
    return selection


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


@pytest.mark.parametrize("policy", sorted(NEEDS_INDEX))
def test_prefix_policies_need_an_index(policy: str) -> None:
    with pytest.raises(ValueError, match="needs a prefix index"):
        Router(Registry([Worker("a", httpx.URL("http://127.0.0.1:8000"))]), policy)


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


# --- Prefix-aware routing


def test_same_prefix_returns_to_the_same_worker() -> None:
    r = fleet("prefix-aware", "a", "b")
    first = pick(r, "pppp1")
    again = [pick(r, f"pppp{n}") for n in range(2, 5)]
    assert (first.worker.id, first.route_reason, first.prefix_matched_bytes) == ("a", "no_match", 0)
    assert {(s.worker.id, s.route_reason, s.prefix_matched_bytes) for s in again} == {("a", "affinity", 4 * 256)}
    assert pick(r, "qqqq1").worker.id == "b", "a new prefix goes to the least busy worker"


def test_longest_match_wins() -> None:
    r = fleet("prefix-aware", "a", "b")
    assert pick(r, "ppppxxxx").worker.id == "a"
    r.registry.reserve(r.registry.states[0])  # a is busier, so the next unmatched prompt goes to b
    assert pick(r, "qqqq").worker.id == "b"
    r.index.record("b", read_prompt("/v1/completions", body("ppppyyyy")), 0)
    assert pick(r, "ppppyyyyz").worker.id == "b"
    assert pick(r, "ppppxxxxz").worker.id == "a"


def test_a_busy_match_is_left_for_the_idlest_worker() -> None:
    r = fleet("prefix-aware", "a", "b", affinity=Affinity(load_gap=3))
    got = [pick(r, f"pppp{n}") for n in range(4)]
    assert [(s.worker.id, s.route_reason) for s in got] == [
        ("a", "no_match"),
        ("a", "affinity"),
        ("a", "affinity"),
        ("b", "load"),  # a has 3 more than b
    ]
    assert got[3].prefix_matched_bytes == 0, "b has none of it: this request pays for the prefill"
    assert pick(r, "pppp9").worker.id == "b", "now both have the prefix, so the less busy one wins"


def test_a_short_match_is_ignored() -> None:
    r = fleet("prefix-aware", "a", "b", affinity=Affinity(min_match_bytes=3 * BLOCK_BYTES))
    assert pick(r, "pp1").worker.id == "a"
    second = pick(r, "pp2")
    assert (second.worker.id, second.route_reason) == ("b", "no_match")
    pick(r, "ppp1")
    assert pick(r, "ppp2").route_reason == "affinity"


def test_prompts_without_a_prefix_balance_like_least_request() -> None:
    r = fleet("prefix-aware", "a", "b")
    for _ in range(10):
        r.pick(SCOPE, b'{"messages": []}')
    assert in_flight(r) == {"a": 5, "b": 5}


def test_a_restarted_worker_loses_its_affinity() -> None:
    r = fleet("prefix-aware", "a", "b")
    assert pick(r, "pppp1").worker.id == "a"
    finish(r, "a")
    for ok in (False, False, True):  # down after two failures, then back
        r.registry.record_probe("a", ok, "test")
    after = pick(r, "pppp2")
    assert (after.route_reason, after.prefix_matched_bytes) == ("no_match", 0)


def test_prefix_hash_keeps_a_prefix_together_at_any_load() -> None:
    r = fleet("prefix-hash", "a", "b", affinity=Affinity(load_gap=1))
    homes = {p: {pick(r, p * 4 + str(n)).worker.id for n in range(5)} for p in "abcdefghijklmnop"}
    assert all(len(ids) == 1 for ids in homes.values()), homes
    assert set.union(*homes.values()) == {"a", "b"}, "different prefixes spread out"


def test_the_index_is_kept_under_policies_that_ignore_it() -> None:
    r = fleet("round-robin", "a")
    got = [pick(r, "pppp1"), pick(r, "pppp1")]
    assert [(s.prefix_matched_bytes, s.route_reason) for s in got] == [(0, None), (5 * 256, None)]
    assert r.snapshot()["workers"][0]["prefix"]["matched_bytes"] == 5 * 256


def test_snapshot_counts_reasons_per_worker() -> None:
    r = fleet("prefix-aware", "a", "b")
    for n in range(3):
        pick(r, f"pppp{n}")
    assert [w["prefix"]["reasons"] for w in r.snapshot()["workers"]] == [{"no_match": 1, "affinity": 2}, {}]


@pytest.mark.parametrize("kw", [{"load_gap": 0}, {"min_match_bytes": 0}])
def test_affinity_rejects_bad_settings(kw: dict) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        Affinity(**kw)
