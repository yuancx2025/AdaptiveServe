"""The pieces of the Week 5 job that must agree with each other, and its two
helpers. The job itself needs a cluster."""

from __future__ import annotations

import asyncio
import csv
import json
import re
from pathlib import Path

import pytest

from benchmarks import week5_predict, week5_report
from benchmarks.drill_requests import rows, summary
from benchmarks.limit_check import check
from mockworker import Config as MockConfig
from mockworker import Server as MockServer
from tests.e2e.test_multiworker import gateway

ROOT = Path(__file__).resolve().parents[2]
JOB = (ROOT / "deploy/slurm/week5-admission.sbatch").read_text()


def setting(name: str) -> str:
    """A default in the job script: NAME=${NAME:-value} or NAME=value."""
    found = re.search(rf'\b{name}=(?:\$\{{{name}:-)?"?([^"}}\s]+(?: P\d[^"}}]*)?)', JOB)
    assert found, name
    return found[1]


def test_the_job_runs_the_cells_that_were_predicted() -> None:
    cells = [f"{c.workload}:{c.rate}:{c.rounds}" for c in week5_predict.CELLS]
    assert setting("CELLS").split() == cells
    for c in week5_predict.CELLS:
        assert int(setting(f"DURATION_{c.workload}")) == c.seconds
    assert int(setting("MAX_IN_FLIGHT")) == week5_predict.LIMIT
    assert int(setting("WARMUP_SECONDS")) == week5_predict.WARMUP_S
    assert float(setting("COST_ALPHA")) == week5_predict.QUEUE_WEIGHT
    assert float(setting("COST_PREFILL_MS")) == week5_predict.PREFILL_MS
    assert (int(setting("TTFT_SLO_MS")), int(setting("TPOT_SLO_MS"))) == (
        week5_predict.TTFT_SLO_MS,
        week5_predict.TPOT_SLO_MS,
    )


def test_the_committed_predictions_are_what_the_script_writes() -> None:
    """The report quotes this file, so it must not be edited or left behind. One
    row stands for all of them, because each takes seconds to simulate."""
    with (ROOT / "experiments/predictions/week5/cells.csv").open(newline="") as f:
        committed = list(csv.DictReader(f))
    arms = [
        (c.workload, str(c.rate), limit) for c in week5_predict.CELLS for limit in ("off", str(week5_predict.LIMIT))
    ]
    assert [(r["workload"], r["rate"], r["limit"]) for r in committed] == arms
    p4 = week5_predict.CELLS[1]
    again = week5_predict.row(p4, week5_predict.LIMIT, seeds=5)
    assert {k: str(v) for k, v in again.items()} == committed[3]


def committed_csv(name: str) -> list[dict[str, str]]:
    with (ROOT / "docs/reports/week5" / name).open(newline="") as f:
        return list(csv.DictReader(f))


def as_text(row: dict[str, object]) -> dict[str, str]:
    return {k: str(v) for k, v in row.items()}


def test_report_05s_figure_is_drawn_from_the_committed_evidence(monkeypatch) -> None:
    monkeypatch.chdir(ROOT)
    rows = week5_report.shares()
    assert (ROOT / "docs/reports/week5/requests.svg").read_text() == week5_report.figure(rows)
    assert [as_text(r) for r in rows] == committed_csv("requests.csv")
    for r in rows:
        assert sum(float(r[p]) for p in week5_report.PARTS) == pytest.approx(1, abs=2e-4), r


def test_report_05s_explanation_of_the_drill_can_be_simulated_again() -> None:
    """The row that stands for the drill. The report compares it with the GPU."""
    drill = week5_report.SURVIVOR[1]
    assert as_text(week5_report.survivor(*drill)) == committed_csv("survivor-simulated.csv")[1]


# --- limit_check.py


def fleet(serve, limit: int, slots: int = 3) -> str:
    """Two engines that run `slots` requests at a time and queue the rest, like vLLM."""
    cfg = MockConfig(ttft=0.05, itl=0.02, max_running=slots)
    upstreams = {i: serve(MockServer(cfg), lifespan="off") for i in "ab"}
    return gateway(serve, "cost-aware", upstreams, interval=60, index_blocks=100, limit=limit)


def test_limit_check_passes_when_the_limit_holds(serve) -> None:
    result, problems = asyncio.run(check(fleet(serve, 4), 4, "mock", 12, 30), debug=False)
    assert problems == []
    assert (result["accepted"], result["rejected"]) == (8, 4)
    assert result["peak_running_plus_waiting"] == result["peak_in_flight"] == {"a": 4, "b": 4}


@pytest.mark.parametrize(
    ("limit", "requests", "wrong"),
    [
        (0, 12, {"limit is not 4", "nothing was rejected", "over the limit"}),  # the flag is missing
        (5, 14, {"limit is not 4", "over the limit"}),
        (3, 12, {"limit is not 4", "only 6 accepted", "never reached"}),
    ],
)
def test_limit_check_fails_when_it_does_not(serve, limit: int, requests: int, wrong: set[str]) -> None:
    _, problems = asyncio.run(check(fleet(serve, limit), 4, "mock", requests, 30), debug=False)
    assert all(any(w in p for p in problems) for w in wrong), problems


# --- drill_requests.py


def line(msg: str, **fields: object) -> str:
    return json.dumps({"time": "2026-12-31T10:00:00.500+00:00", "level": "INFO", "msg": msg, **fields})


def test_drill_requests_publishes_only_the_allowed_fields(tmp_path) -> None:
    done = {"request_id": "from-the-client", "path": "/v1/completions", "status": 200, "bytes": 9, "truncated": False}
    log = tmp_path / "gateway.log"
    log.write_text(
        "\n".join(
            [
                "Traceback (most recent call last): not the gateway's JSON",
                line("listening", addr="node-17:8080"),
                line("request finished", **done, outcome="ok", worker="a", attempts=1),
                line("worker health changed", worker="b", reason="refused", **{"from": "up", "to": "down"}),
                line("request finished", **done, outcome="ok", worker="a", attempts=2, first_worker="b"),
                line("request finished", **{**done, "truncated": True}, outcome="upstream_error", worker="b",
                     attempts=1, error="ReadError at node-17"),
                line("request finished", **{**done, "status": 429}, outcome="rejected"),
                line("worker health changed", worker="b", reason="node-17: timeout", **{"from": "up", "to": "down"}),
            ]
        )
    )  # fmt: skip
    table = rows(log)
    text = json.dumps(table)
    assert "node-17" not in text and "from-the-client" not in text
    got = summary(table)
    assert got["requests"] == 4
    assert got["by_status_and_outcome"] == {"200 ok": 2, "200 upstream_error cut": 1, "429 rejected": 1}
    assert got["answered_by_a_second_worker"] == 1
    assert [(w["worker"], w["reason"]) for w in got["worker_down"]] == [("b", "refused"), ("b", "probe")]
    assert table[0]["unix_time"] == 1798711200.5
    assert len(rows(log, since=1798711200.5)) == len(table) and rows(log, since=1798711201) == []
