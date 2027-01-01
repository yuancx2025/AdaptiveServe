from __future__ import annotations

import json
import logging
import random
from collections import Counter

import httpx
import pytest

from gateway.cacheview import SPECULATIONS, CacheView
from gateway.cost import CostModel, Work
from gateway.kvindex import BLOCK_BYTES, Prompt, read_prompt
from gateway.proxy import Outcome, Rejected, RequestState, Selection, Worker
from gateway.registry import Registry, WorkerState
from gateway.router import NEEDS_INDEX, POLICIES, Affinity, Candidate, Router, cost_aware

SCOPE: dict = {"path": "/v1/completions"}


@pytest.fixture(autouse=True)
def no_registry_errors(caplog):
    """The registry logs an error for a release that matches no reservation
    or frees the wrong work. In these tests that is always a bug."""
    with caplog.at_level(logging.ERROR, logger="gateway.registry"):
        yield
    assert [r.getMessage() for r in caplog.records if r.name == "gateway.registry"] == []


def fleet(
    policy: str,
    *ids: str,
    up: tuple[str, ...] | None = None,
    affinity: Affinity | None = None,
    cost: CostModel | None = None,
    speculation: str = "lru",
    limit: int = 0,
) -> Router:
    reg = Registry([Worker(i, httpx.URL(f"http://127.0.0.1:{8000 + n}")) for n, i in enumerate(ids)])
    for i in ids if up is None else up:
        reg.record_probe(i, True, "test")
    return Router(reg, policy, CacheView(ids, speculation, 1000 * BLOCK_BYTES), affinity, cost, max_in_flight=limit)


def body(blocks: str) -> bytes:
    """A request whose prompt is one full index block per letter."""
    return json.dumps({"prompt": "".join(b * BLOCK_BYTES for b in blocks) + "end"}).encode()


def pick(router: Router, blocks: str) -> Selection:
    selection = router.pick(SCOPE, body(blocks))
    assert isinstance(selection, Selection)
    return selection


def pick_id(router: Router) -> str | None:
    selection = router.pick(SCOPE, b"")
    return selection.worker.id if selection else None


def cache(router: Router, worker: str, blocks: str) -> None:
    """Makes the index believe that the worker has this prompt."""
    [state] = [s for s in router.registry.states if s.worker.id == worker]
    prompt = read_prompt(SCOPE["path"], body(blocks))
    router.index.match(worker, state.transitions, prompt)  # its first look at a worker drops what it had
    router.index.record(worker, prompt, 0)


def finish(router: Router, selection: Selection) -> None:
    """What the proxy does when a request ends: release, then record."""
    rs = RequestState(
        id="r",
        method="POST",
        path="/v1/completions",
        start=0,
        worker=selection.worker,
        outcome=Outcome.OK,
        selection=selection,
    )
    router.release(rs)
    router.record(rs)


def ledger(router: Router) -> dict[str, tuple[int, int, int]]:
    return {
        s.worker.id: (s.in_flight, s.reserved_prefill_tokens, s.reserved_decode_tokens) for s in router.registry.states
    }


def indexed(router: Router) -> dict[str, int]:
    return {w["id"]: w["prefix"]["indexed_blocks"] for w in router.snapshot()["workers"]}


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
        selection = pick(r, "")
        seen.append(selection.worker.id)
        finish(r, selection)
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
        r.pick(SCOPE, body("pppp"))
    assert ledger(r) == {"a": (0, 0, 0)}
    assert indexed(r) == {"a": 0}


@pytest.mark.parametrize("policy", POLICIES)
def test_a_retry_goes_to_another_worker_whatever_the_policy_prefers(policy: str) -> None:
    """a has the prefix and is idle, so every policy that looks would choose it."""
    r = fleet(policy, "a", "b", "c", up=("a", "b"))
    cache(r, "a", "pppp")
    first = r.pick(SCOPE, body("pppp"), exclude=("a",))
    assert isinstance(first, Selection) and (first.worker.id, first.route_reason) == ("b", "retry")
    assert first.prefix_matched_bytes == 0
    assert [s.in_flight for s in r.registry.states] == [0, 1, 0]
    assert r.snapshot()["workers"][1]["prefix"]["reasons"] == {"retry": 1}
    assert r.pick(SCOPE, body("pppp"), exclude=("a", "b")) is None, "c is down, and nothing may be reserved"
    assert [s.in_flight for s in r.registry.states] == [0, 1, 0]


def everything(r: Router) -> tuple:
    """All the routing state that a request could change, except the count of rejections."""
    index = {i: list(w.blocks) for i, w in r.index._assumed._workers.items()}
    return r.snapshot()["workers"], index, r._last


def test_a_full_choice_spills_only_to_a_quiet_worker() -> None:
    """Everyone wants p, which is cached on a. With a limit of 4, "quiet" is 0 or 1 in flight."""
    r = fleet("prefix-aware", "a", "b", affinity=Affinity(load_gap=100), limit=4)
    cache(r, "a", "pppppp")
    for _ in range(4):
        selection = pick(r, "pppppp")
        assert (selection.worker.id, selection.route_reason) == ("a", "affinity")
    b = r.registry.states[1]
    b.in_flight = 2
    before = everything(r)
    assert r.pick(SCOPE, body("pppppp")) == Rejected(), "b has room, but is too busy to compute the prefix again"
    assert everything(r) == before, "a rejection must leave no trace but its count"
    b.in_flight = 1
    selection = pick(r, "pppppp")
    assert (selection.worker.id, selection.route_reason, selection.prefix_matched_bytes) == ("b", "spill", 0)
    assert r.snapshot()["admission"] == {"max_in_flight": 4, "rejected": 1}
    assert r.snapshot()["workers"][1]["prefix"]["reasons"] == {"spill": 1}


def test_when_every_worker_is_full_the_prompt_is_not_even_read(monkeypatch) -> None:
    r = fleet("cost-aware", "a", "b", "c", up=("a", "b"), limit=1)
    assert {pick(r, "p").worker.id for _ in range(2)} == {"a", "b"}
    before = everything(r)
    monkeypatch.setattr("gateway.router.read_prompt", None)
    assert r.pick(SCOPE, body("q")) == Rejected()
    assert everything(r) == before


def test_no_worker_up_is_not_a_rejection() -> None:
    r = fleet("round-robin", "a", up=(), limit=1)
    assert r.pick(SCOPE, b"") is None
    assert r.rejected == 0


def test_a_retry_obeys_the_limit_and_stays_a_retry() -> None:
    r = fleet("cost-aware", "a", "b", limit=2)
    b = r.registry.states[1]
    b.in_flight = 1
    selection = r.pick(SCOPE, body("p"), exclude=("a",))
    assert isinstance(selection, Selection) and (selection.worker.id, selection.route_reason) == ("b", "retry")
    assert r.pick(SCOPE, body("p"), exclude=("a",)) == Rejected(), "a is idle, but it is the one that failed"


@pytest.mark.parametrize("policy", POLICIES)
def test_no_worker_ever_passes_its_limit(policy: str) -> None:
    """Random arrivals and endings, with a worker that comes and goes. Nothing
    is rejected while a worker is quiet, whatever the policy prefers."""
    rng = random.Random(policy)
    limit = 5
    r = fleet(policy, "a", "b", "c", limit=limit, cost=CostModel(queue_weight=0))  # so cost-aware ignores load
    held: list[Selection] = []
    outcomes: Counter[str] = Counter()
    for step in range(3000):
        if step % 100 == 0:
            r.registry.record_probe("c", True, "test")
        elif step % 100 == 70:
            r.registry.record_refused("c")
        if held and rng.random() < 0.45:
            finish(r, held.pop(rng.randrange(len(held))))
            continue
        up = [s.in_flight for s in r.registry.states if s.health == "up"]
        got = r.pick(SCOPE, body(rng.choice(["pppp", "pppp", "qqqq", "rr"])))
        if isinstance(got, Selection):
            held.append(got)
            outcomes[str(got.route_reason)] += 1
        else:
            assert got == Rejected() and all(2 * n >= limit for n in up), up
            outcomes["rejected"] += 1
        assert all(s.in_flight <= limit for s in r.registry.states)
    assert outcomes["rejected"] == r.rejected > 0
    if policy not in ("round-robin", "least-request"):
        assert outcomes["spill"] > 0
    for selection in held:
        finish(r, selection)
    assert [(s.in_flight, s.reserved_prefill_tokens, s.reserved_decode_tokens) for s in r.registry.states] == [
        (0, 0, 0)
    ] * 3


def test_an_attempt_can_end_differently_from_its_request() -> None:
    r = fleet("round-robin", "a", "b")
    selection = pick(r, "p")
    rs = RequestState("r", "POST", "/v1/completions", 0, worker=selection.worker, selection=selection)
    r.release(rs)
    r.record(rs, Outcome.UPSTREAM_ERROR)
    assert rs.outcome is None, "the request goes on"
    assert r.registry.states[0].outcomes == {"upstream_error": 1}


def test_finished_request_frees_its_slot_and_counts_its_outcome() -> None:
    r = fleet("round-robin", "a")
    finish(r, pick(r, ""))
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
    first = pick(r, "pppp1")
    assert first.worker.id == "a"
    finish(r, first)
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


# --- Speculation: how long a prompt that was sent is assumed to be cached


@pytest.mark.parametrize("policy", POLICIES)
def test_in_flight_prompts_are_forgotten_when_their_requests_end(policy: str) -> None:
    r = fleet(policy, "a", "b", speculation="in-flight")
    selections = [pick(r, p) for p in ("pppp1", "pppp2", "qqqq1", "pppp1", "")]
    assert sum(indexed(r).values()) > 0
    for s in selections:
        finish(r, s)
    assert indexed(r) == {"a": 0, "b": 0}


@pytest.mark.parametrize("policy", POLICIES)
def test_the_in_flight_index_holds_the_prompts_of_running_requests_and_no_others(policy: str) -> None:
    """Through spills, rejections, retries, and a worker that comes and goes."""
    rng = random.Random(policy)
    r = fleet(policy, "a", "b", "c", speculation="in-flight", limit=4, cost=CostModel(queue_weight=0))
    held: list[Selection] = []
    seen: Counter[str] = Counter()
    for step in range(2000):
        if step % 100 == 0:
            r.registry.record_probe("c", True, "test")
        elif step % 100 == 70:
            r.registry.record_refused("c")
        x = rng.random()
        if held and x < 0.4:
            finish(r, held.pop(rng.randrange(len(held))))
        else:
            failed = held.pop(rng.randrange(len(held))) if held and x > 0.9 else None
            exclude = (failed.worker.id,) if failed else ()
            got = r.pick(SCOPE, body(rng.choice(["pppp1", "pppp2", "ppqq", "rr"])), exclude)
            if failed:
                finish(r, failed)  # like the proxy, which frees the first worker once it has the second
            if isinstance(got, Selection):
                held.append(got)
                seen[str(got.route_reason)] += 1
            else:
                seen["rejected"] += 1
        running = {i: {key for s in held if s.worker.id == i for key in s.prompt.blocks} for i in "abc"}
        assert indexed(r) == {i: len(keys) for i, keys in running.items()}
    assert seen["retry"] and seen["rejected"]


@pytest.mark.parametrize(
    ("speculation", "burst", "later"),
    [
        ("none", ["no_match"] * 3, "no_match"),  # sees neither the burst nor the past
        ("in-flight", ["no_match", "affinity", "affinity"], "no_match"),
        ("lru", ["no_match", "affinity", "affinity"], "affinity"),
    ],
)
def test_speculation_decides_what_routing_can_follow(speculation: str, burst: list[str], later: str) -> None:
    r = fleet("prefix-aware", "a", "b", speculation=speculation)
    together = [pick(r, f"pppp{n}") for n in range(3)]
    assert [s.route_reason for s in together] == burst
    for s in together:
        finish(r, s)
    assert pick(r, "pppp9").route_reason == later


@pytest.mark.parametrize("speculation", SPECULATIONS)
def test_snapshot_shows_the_speculation_setting(speculation: str) -> None:
    assert fleet("cost-aware", "a", speculation=speculation).snapshot()["index"] == {
        "feed": "none",
        "speculation": speculation,
    }
    without = Router(Registry([Worker("a", httpx.URL("http://127.0.0.1:8000"))]), "least-request")
    assert "index" not in without.snapshot()


def test_block_keys_stay_out_of_a_printed_selection() -> None:
    s = pick(fleet("prefix-aware", "a"), "pppp")
    assert s.prompt is not None and len(s.prompt.blocks) == 4
    assert "prompt=" not in repr(s) and repr(s.prompt.blocks[0]) not in repr(s)


@pytest.mark.parametrize("kw", [{"load_gap": 0}, {"min_match_bytes": 0}])
def test_affinity_rejects_bad_settings(kw: dict) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        Affinity(**kw)


# --- Work ledger (every policy)


def completion(prompt: str, max_tokens: int | None = None) -> bytes:
    request: dict = {"prompt": prompt}
    if max_tokens is not None:
        request["max_tokens"] = max_tokens
    return json.dumps(request).encode()


@pytest.mark.parametrize("policy", POLICIES)
def test_every_policy_reserves_work_and_releases_exactly_it(policy: str) -> None:
    r = fleet(policy, "a", "b")
    bodies = [completion("p" * 4 * BLOCK_BYTES + str(n), max_tokens=10 * (n + 1)) for n in range(6)]
    bodies += [b'{"messages": []}', b"not json"]  # unreadable: prefill 0, the default output
    selections = [r.pick(SCOPE, b) for b in bodies]
    assert all(s is not None and s.work is not None for s in selections)
    for wid, (n, prefill, decode) in ledger(r).items():
        mine = [s.work for s in selections if s and s.work and s.worker.id == wid]
        assert (n, prefill, decode) == (
            len(mine),
            sum(w.prefill_tokens for w in mine),
            sum(w.decode_tokens for w in mine),
        )
    assert sum(s.work.decode_tokens for s in selections if s and s.work) == 210 + 2 * 256
    for s in reversed(selections):
        assert s is not None
        finish(r, s)
    assert ledger(r) == {"a": (0, 0, 0), "b": (0, 0, 0)}


def test_work_counts_only_what_the_chosen_worker_must_prefill() -> None:
    r = fleet("prefix-aware", "a", "b", cost=CostModel(bytes_per_token=1.0))
    first = pick(r, "pppp1")
    again = pick(r, "pppp2")  # 4 blocks cached on a, then "2" and "end"
    assert first.work == Work(5 * BLOCK_BYTES + 3, 256)
    assert (again.worker.id, again.work) == ("a", Work(BLOCK_BYTES + 3, 256))


def test_without_an_index_the_ledger_still_counts_the_whole_prompt() -> None:
    reg = Registry([Worker("a", httpx.URL("http://127.0.0.1:8000"))])
    reg.record_probe("a", True, "test")
    r = Router(reg, "least-request")
    s = r.pick(SCOPE, completion("x" * 1000, max_tokens=32))
    assert s is not None and s.work == Work(250, 32)
    assert s.prompt_bytes is None, "no index, so nothing about prefixes is reported"


# --- Cost-aware routing (pure policy)

# One byte per token; 1 ms per prefill token, 1 per decode token, so scores
# are easy to count. Each scenario below says what the score is.
UNIT = CostModel(prefill_ms_per_token=1.0, decode_ms_per_token=1.0, queue_weight=1.0, bytes_per_token=1.0)


def cand(name: str, matched: int = 0, prefill: int = 0, decode: int = 0, in_flight: int = 0) -> Candidate:
    ws = WorkerState(Worker(name, httpx.URL(f"http://{name}")))
    ws.reserved_prefill_tokens, ws.reserved_decode_tokens, ws.in_flight = prefill, decode, in_flight
    return Candidate(ws, matched)


def choose(candidates: list[Candidate], size: int = 1000, model: CostModel = UNIT) -> tuple[str, str | None]:
    chosen, reason = cost_aware(candidates, Prompt(size, (), 16), model)
    return chosen.state.worker.id, reason


def test_cost_aware_with_equal_load_follows_the_cache() -> None:
    assert choose([cand("a", matched=100), cand("b", matched=600)]) == ("b", "affinity")


def test_cost_aware_leaves_a_cache_once_its_queue_outweighs_it() -> None:
    # b saves 600 of 1000 prefill tokens: a scores 1000, b 400 + its queue.
    assert choose([cand("a"), cand("b", matched=600, decode=599)]) == ("b", "affinity")
    assert choose([cand("a"), cand("b", matched=600, decode=601)]) == ("a", "load")


def test_cost_aware_weighs_work_not_request_count() -> None:
    """Least-request would pick b (1 request); a's 3 short ones are less work."""
    a = cand("a", prefill=30, decode=3 * 16, in_flight=3)
    b = cand("b", prefill=10, decode=2000, in_flight=1)
    assert choose([a, b]) == ("a", "no_match")


def test_cost_aware_ties_go_to_the_next_worker_in_turn() -> None:
    assert choose([cand("b"), cand("a")]) == ("b", "no_match")
    assert choose([cand("a", matched=300), cand("b", matched=300)]) == ("a", "affinity")


def test_cost_aware_with_zero_queue_weight_always_follows_the_longest_match() -> None:
    cache_only = CostModel(queue_weight=0.0, bytes_per_token=1.0)
    busy = cand("a", matched=200, prefill=10**6, decode=10**6, in_flight=500)
    assert choose([cand("b", matched=100), busy], model=cache_only) == ("a", "affinity")


def test_cost_aware_counts_a_short_match_by_what_it_saves() -> None:
    """No minimum match: one cached block is worth one block of prefill."""
    assert choose([cand("a", decode=100), cand("b", matched=256, decode=400)]) == ("a", "load")
    assert choose([cand("a", decode=100), cand("b", matched=256, decode=150)]) == ("b", "affinity")


# --- Cost-aware routing through the router


def p2_request(prefix: str, n: int) -> bytes:
    """Week 3's P2 shape at 4 bytes per token: 3,072 shared tokens, a short
    unique tail, 64 out."""
    return completion(prefix * 48 * BLOCK_BYTES + f"-{n}", max_tokens=64)


def test_cost_aware_keeps_a_prefix_together_while_load_is_low() -> None:
    r = fleet("cost-aware", "a", "b")
    got = [r.pick(SCOPE, p2_request("p", n)) for n in range(5)]
    assert [(s.worker.id, s.route_reason) for s in got if s] == [("a", "no_match")] + [("a", "affinity")] * 4
    assert all(s is not None and s.score is not None for s in got)
    assert got[1] is not None and got[1].score is not None and got[1].score.queue > 0, "the first is still on a"
    new_prefix = r.pick(SCOPE, p2_request("q", 0))
    assert new_prefix is not None and new_prefix.worker.id == "b", "a new prefix goes where there is less work"


def test_cost_aware_follows_short_prompts_only_while_the_queue_is_tiny() -> None:
    """A 513-token prompt saves about 37 ms of prefill; one queued request
    with the default 256 output tokens costs 0.3 × 325 ≈ 97. So the second
    request with this prefix already goes to the idle worker."""
    r = fleet("cost-aware", "a", "b")
    got = [pick(r, f"pppppppp{n}") for n in range(2)]
    assert [(s.worker.id, s.route_reason) for s in got] == [("a", "no_match"), ("b", "load")]


def test_cost_aware_diverts_from_a_busy_cache_and_returns_when_it_frees() -> None:
    r = fleet("cost-aware", "a", "b")
    first = r.pick(SCOPE, p2_request("p", 0))
    assert first is not None and first.worker.id == "a"
    a = r.registry.states[0]
    long_stream = Work(0, 2000)  # 0.3 × 1.27 × 2,000 ≈ 762 > the 223 that a's cache saves
    r.registry.reserve(a, long_stream)
    diverted = r.pick(SCOPE, p2_request("p", 1))
    assert diverted is not None and (diverted.worker.id, diverted.route_reason) == ("b", "load")
    r.registry.release("a", long_stream)
    back = r.pick(SCOPE, p2_request("p", 2))
    assert back is not None and (back.worker.id, back.route_reason) == ("a", "affinity")


def test_snapshot_and_startup_config_show_each_policys_own_settings() -> None:
    def config(policy: str) -> set[str]:
        snap = fleet(policy, "a").snapshot()
        return set(snap) - {"policy", "workers", "index"}  # the index's setting is not a policy's

    assert config("least-request") == config("round-robin") == {"work_estimate"}
    assert config("prefix-aware") == config("prefix-hash") == {"affinity", "work_estimate"}
    assert config("cost-aware") == {"cost"}
    w = fleet("cost-aware", "a").snapshot()["workers"][0]
    assert (w["reserved_prefill_tokens"], w["reserved_decode_tokens"]) == (0, 0)
