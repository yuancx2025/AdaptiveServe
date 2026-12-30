"""The drill must wait for the benchmark client, not its process launch."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def run_wait(tmp_path: Path, worker: str, timeout: int = 2) -> subprocess.CompletedProcess[str]:
    script = r"""
export REPO_DIR="$1" RUN_DIR="$2"
source "$REPO_DIR/deploy/slurm/common.sh"
mkdir -p "$RUN_DIR/results"
log="$RUN_DIR/results/fake.log"
bash -c "$3" >"$log" 2>&1 &
pid=$!
trap 'wait "$pid" || true' EXIT
wait_bench_start fake "$pid" "$4"
grep -Fxq 'Starting main benchmark run...' "$log"
"""
    return subprocess.run(
        ["bash", "-c", script, "test", str(ROOT), str(tmp_path), worker, str(timeout)],
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_waits_for_traffic_marker_after_client_initialization(tmp_path: Path) -> None:
    result = run_wait(
        tmp_path,
        "echo initializing; sleep 0.2; echo 'Starting main benchmark run...'; sleep 0.5",
    )
    assert result.returncode == 0, result.stderr


def test_client_exit_before_start_fails_the_drill(tmp_path: Path) -> None:
    result = run_wait(tmp_path, "echo 'missing dependency'; exit 1")
    assert result.returncode != 0
    assert "benchmark exited before traffic started" in result.stderr


def test_client_start_timeout_fails_the_drill(tmp_path: Path) -> None:
    result = run_wait(tmp_path, "sleep 2", timeout=1)
    assert result.returncode != 0
    assert "benchmark did not start within 1s" in result.stderr
