from __future__ import annotations

import logging

import httpx
import pytest

import gateway.registry as registry_module
from gateway.cost import Work
from gateway.proxy import Outcome, Worker
from gateway.registry import Health, Registry


def workers(*ids: str) -> list[Worker]:
    return [Worker(i, httpx.URL(f"http://127.0.0.1:{8000 + n}")) for n, i in enumerate(ids)]


@pytest.mark.parametrize(
    ("ws", "kw", "match"),
    [
        ([], {}, "at least one worker"),
        (workers("a", "a"), {}, "duplicate worker ID: a"),
        (
            [Worker("a", httpx.URL("http://127.0.0.1:8000")), Worker("b", httpx.URL("http://127.0.0.1:8000/"))],
            {},
            "duplicate worker URL",
        ),
        (workers("a"), {"fail_threshold": 0}, "fail threshold"),
    ],
)
def test_rejects_bad_config(ws: list[Worker], kw: dict, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        Registry(ws, **kw)


def test_starts_unknown_and_empty() -> None:
    reg = Registry(workers("a", "b"))
    assert [(s.worker.id, s.health, s.in_flight) for s in reg.states] == [
        ("a", Health.UNKNOWN, 0),
        ("b", Health.UNKNOWN, 0),
    ]


def test_release_and_outcomes_are_counted_apart() -> None:
    reg = Registry(workers("a"))
    a = reg.states[0]
    reg.reserve(a)
    reg.reserve(a)
    assert a.in_flight == 2
    reg.release("a")
    assert (a.in_flight, a.outcomes) == (1, {})
    reg.record_outcome("a", Outcome.OK)
    assert (a.in_flight, a.outcomes) == (1, {"ok": 1})
    reg.release("a")
    reg.record_outcome("a", Outcome.CLIENT_CANCELLED)
    assert (a.in_flight, a.outcomes) == (0, {"ok": 1, "client_cancelled": 1})


@pytest.mark.parametrize(("worker_id", "msg"), [("a", "without a reservation"), ("nope", "unknown worker")])
def test_bad_release_is_logged_and_clamped(caplog, worker_id: str, msg: str) -> None:
    reg = Registry(workers("a"))
    with caplog.at_level(logging.ERROR, logger="gateway.registry"):
        reg.release(worker_id)  # must not raise
    assert reg.states[0].in_flight == 0
    assert len(caplog.records) == 1 and msg in caplog.records[0].getMessage()
    assert reg.ledger_corrections == 1


def reserved(reg: Registry, i: int = 0) -> tuple[int, int, int]:
    s = reg.states[i]
    return s.in_flight, s.reserved_prefill_tokens, s.reserved_decode_tokens


def test_work_is_reserved_and_released_with_the_slot() -> None:
    reg = Registry(workers("a"))
    a = reg.states[0]
    reg.reserve(a, Work(100, 64))
    reg.reserve(a, Work(30, 16))
    assert reserved(reg) == (2, 130, 80)
    reg.release("a", Work(100, 64))
    assert reserved(reg) == (1, 30, 16)
    reg.release("a", Work(30, 16))
    assert reserved(reg) == (0, 0, 0)
    assert reg.ledger_corrections == 0


def test_releasing_more_work_than_reserved_clamps_each_counter_and_logs(caplog) -> None:
    reg = Registry(workers("a"))
    a = reg.states[0]
    reg.reserve(a, Work(100, 10))
    reg.reserve(a, Work(0, 10))
    with caplog.at_level(logging.ERROR, logger="gateway.registry"):
        reg.release("a", Work(50, 64))  # decode underflows, prefill does not
    assert reserved(reg) == (1, 50, 0)
    assert [r.getMessage() for r in caplog.records] == ["release of more work than reserved"]
    assert reg.ledger_corrections == 1


def test_work_left_with_nothing_in_flight_is_logged_and_cleared(caplog) -> None:
    """A release that freed less than its reservation would skew every later
    pick on that worker. Once nothing is in flight, nothing can be reserved."""
    reg = Registry(workers("a"))
    reg.reserve(reg.states[0], Work(100, 64))
    with caplog.at_level(logging.ERROR, logger="gateway.registry"):
        reg.release("a")  # the bug: released without its work
    assert reserved(reg) == (0, 0, 0)
    assert [r.getMessage() for r in caplog.records] == ["work left reserved with nothing in flight"]
    assert reg.ledger_corrections == 1


def test_a_duplicate_release_leaves_the_work_ledger_at_zero(caplog) -> None:
    reg = Registry(workers("a"))
    reg.reserve(reg.states[0], Work(100, 64))
    reg.release("a", Work(100, 64))
    with caplog.at_level(logging.ERROR, logger="gateway.registry"):
        reg.release("a", Work(100, 64))
    assert reserved(reg) == (0, 0, 0)
    assert [r.getMessage() for r in caplog.records] == ["release without a reservation"]
    assert reg.ledger_corrections == 1


# (start, probe results, threshold) -> (end health, transitions)
HEALTH_CASES = [
    (Health.UNKNOWN, [True], 2, Health.UP, 1),
    (Health.UNKNOWN, [False], 2, Health.DOWN, 1),
    (Health.UP, [True, True], 2, Health.UP, 0),
    (Health.UP, [False], 2, Health.UP, 0),
    (Health.UP, [False, False], 2, Health.DOWN, 1),
    (Health.UP, [False, True, False], 2, Health.UP, 0),  # a success resets the count
    (Health.UP, [False, False], 3, Health.UP, 0),
    (Health.UP, [False, False, False], 3, Health.DOWN, 1),
    (Health.DOWN, [False], 2, Health.DOWN, 0),
    (Health.DOWN, [True], 2, Health.UP, 1),
]


@pytest.mark.parametrize(("start", "probes", "threshold", "end", "transitions"), HEALTH_CASES)
def test_health_state_machine(start: Health, probes: list[bool], threshold: int, end: Health, transitions: int) -> None:
    reg = Registry(workers("a"), fail_threshold=threshold)
    a = reg.states[0]
    if start is not Health.UNKNOWN:
        reg.record_probe("a", start is Health.UP, "setup")
        a.transitions = 0
    for ok in probes:
        reg.record_probe("a", ok, "test")
    assert (a.health, a.transitions) == (end, transitions)


def test_health_changes_are_logged(caplog) -> None:
    reg = Registry(workers("a"), fail_threshold=2)
    with caplog.at_level(logging.INFO, logger="gateway.registry"):
        reg.record_probe("a", True, "200")
        reg.record_probe("a", False, "timeout")
        reg.record_probe("a", False, "connection refused")
    lines = [(r.getMessage(), r.fields) for r in caplog.records]
    up, down = lines[0][1].pop("changed_at"), lines[2][1].pop("changed_at")
    assert up <= down == reg.states[0].last_transition_at
    assert lines == [
        (
            "worker health changed",
            {"worker": "a", "reason": "200", "consecutive_failures": 0, "from": "unknown", "to": "up"},
        ),
        ("worker probe failed", {"worker": "a", "reason": "timeout", "consecutive_failures": 1}),
        (
            "worker health changed",
            {"worker": "a", "reason": "connection refused", "consecutive_failures": 2, "from": "up", "to": "down"},
        ),
    ]


def test_a_refused_connection_takes_an_up_worker_out_at_once(caplog) -> None:
    """No threshold, one transition however many requests are refused, and one
    good probe brings it back. A worker that is not up changes nothing."""
    reg = Registry(workers("a", "b"), fail_threshold=5)
    a, b = reg.states
    reg.record_probe("a", True, "up")
    a.in_flight = 1
    with caplog.at_level(logging.INFO, logger="gateway.registry"):
        reg.record_refused("a")
        reg.record_refused("a")
        reg.record_refused("b")
    assert (a.health, a.transitions, a.in_flight) == (Health.DOWN, 2, 1)
    assert a.last_transition_at is not None
    assert (b.health, b.transitions) == (Health.UNKNOWN, 0)
    [line] = caplog.records
    assert line.getMessage() == "worker health changed"
    assert line.fields == {
        "worker": "a",
        "reason": "refused",
        "consecutive_failures": 0,
        "from": "up",
        "to": "down",
        "changed_at": a.last_transition_at,
    }
    reg.record_probe("a", True, "up")
    assert (a.health, a.transitions) == (Health.UP, 3)


def test_a_refusal_by_an_unknown_worker_is_logged(caplog) -> None:
    Registry(workers("a")).record_refused("nope")  # must not raise
    assert [r.getMessage() for r in caplog.records] == ["connection refused by an unknown worker"]


def test_health_change_keeps_in_flight() -> None:
    reg = Registry(workers("a"), fail_threshold=1)
    a = reg.states[0]
    reg.record_probe("a", True, "up")
    reg.reserve(a)
    reg.record_probe("a", False, "down")
    assert (a.health, a.in_flight) == (Health.DOWN, 1)
    reg.release("a")  # the request that was already running still ends normally
    assert a.in_flight == 0


def test_snapshot(monkeypatch) -> None:
    probe_times = iter((11.0, 12.0))
    monkeypatch.setattr(registry_module, "time", lambda: next(probe_times))
    reg = Registry(workers("a", "b"))
    reg.record_probe("a", True, "up")
    reg.record_probe("a", True, "still up")
    reg.reserve(reg.states[0])
    assert reg.snapshot() == [
        {
            "id": "a",
            "url": "http://127.0.0.1:8000",
            "health": "up",
            "in_flight": 1,
            "reserved_prefill_tokens": 0,
            "reserved_decode_tokens": 0,
            "consecutive_failures": 0,
            "transitions": 1,
            "last_probe_at": 12.0,
            "last_transition_at": 11.0,
            "outcomes": {},
        },
        {
            "id": "b",
            "url": "http://127.0.0.1:8001",
            "health": "unknown",
            "in_flight": 0,
            "reserved_prefill_tokens": 0,
            "reserved_decode_tokens": 0,
            "consecutive_failures": 0,
            "transitions": 0,
            "last_probe_at": None,
            "last_transition_at": None,
            "outcomes": {},
        },
    ]
