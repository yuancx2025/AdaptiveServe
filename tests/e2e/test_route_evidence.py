"""benchmarks/route_sampler.py against a gateway and two mock workers over
real sockets, run as the Slurm jobs run it: a separate process that knows
only the gateway's URL. One stream is held open in prefill, so one worker has
a request in flight and the other has none."""

from __future__ import annotations

import csv
import json
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tests.conftest import wait_for
from tests.e2e.test_e2e import stream
from tests.e2e.test_multiworker import gateway, mock, workers

SCRIPT = Path(__file__).resolve().parents[2] / "benchmarks" / "route_sampler.py"


def sampler(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=10)


def fleet(serve) -> str:
    return gateway(serve, "least-request", {"a": serve(mock(), lifespan="off"), "b": serve(mock(), lifespan="off")})


def held_open(gw: str, ttft_ms: int, pool: ThreadPoolExecutor):
    """Starts one stream that stays in prefill for ttft_ms; returns once the
    gateway has reserved a worker for it."""
    run = pool.submit(stream, gw, 2, {"X-Mock-TTFT-Ms": str(ttft_ms)})
    wait_for(lambda: sum(w["in_flight"] for w in workers(gw).values()) == 1)
    return run


def test_samples_pair_gateway_reservations_with_engine_gauges(serve, tmp_path: Path) -> None:
    gw, out = fleet(serve), tmp_path / "route-samples.csv"
    with ThreadPoolExecutor(1) as pool:
        run = held_open(gw, 2000, pool)
        r = sampler("sample", "--gateway", gw, "--out", str(out), "--interval", "0.2", "--duration", "0.5")
        run.result()
    assert r.returncode == 0, r.stderr
    rows = list(csv.DictReader(out.read_text().splitlines()))
    assert len(rows) >= 4 and {row["worker"] for row in rows} == {"a", "b"}
    for row in rows:
        assert row["health"] == "up"
        assert row["running"] == row["gw_in_flight"], row  # nothing in transit while held in prefill
        assert (row["waiting"], row["kv_usage"]) == ("0", ""), row  # the mock never queues; has no KV gauge
    assert sorted({row["gw_in_flight"] for row in rows}) == ["0", "1"]


def test_snapshot_waits_for_in_flight_requests_to_finish(serve, tmp_path: Path) -> None:
    gw, out = fleet(serve), tmp_path / "routes" / "run-after.json"
    with ThreadPoolExecutor(1) as pool:
        held_open(gw, 300, pool)
        r = sampler("snapshot", "--gateway", gw, "--wait-idle", "5", "--out", str(out))
    assert r.returncode == 0, r.stderr
    snap = json.loads(out.read_text())
    assert snap["policy"] == "least-request"
    assert [w["in_flight"] for w in snap["workers"]] == [0, 0]
    assert sum(w["outcomes"].get("ok", 0) for w in snap["workers"]) == 1


def test_snapshot_records_requests_still_in_flight(serve, tmp_path: Path) -> None:
    gw, out = fleet(serve), tmp_path / "run-after.json"
    with ThreadPoolExecutor(1) as pool:
        run = held_open(gw, 1500, pool)
        r = sampler("snapshot", "--gateway", gw, "--wait-idle", "0.2", "--out", str(out))
        run.result()
    assert r.returncode == 3
    assert "still in flight after 0.2 s" in r.stderr
    assert sum(w["in_flight"] for w in json.loads(out.read_text())["workers"]) == 1


def test_snapshot_of_a_gateway_that_does_not_answer(tmp_path: Path) -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{s.getsockname()[1]}"
    out = tmp_path / "run-before.json"
    r = sampler("snapshot", "--gateway", dead, "--out", str(out))
    assert r.returncode == 1 and "gateway did not answer" in r.stderr
    assert not out.exists()
