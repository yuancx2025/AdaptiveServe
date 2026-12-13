from __future__ import annotations

import csv
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "benchmarks" / "summarize.py"
COMPLETE = {"num_prompts": 20, "completed": 20, "total_input_tokens": 10240, "total_output_tokens": 2560}


def summarize(results: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), str(results), *args], capture_output=True, text=True)


def write_runs(tmp_path: Path, **runs: dict) -> Path:
    for name, data in runs.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(data))
    return tmp_path


def test_complete_run_passes_and_reports_tokens_per_request(tmp_path: Path) -> None:
    r = summarize(write_runs(tmp_path, ttft_in512=COMPLETE, warmup={"completed": 1}), "--expect-output-len", "128")
    assert r.returncode == 0, r.stderr
    rows = list(csv.DictReader(io.StringIO(r.stdout)))
    assert [row["name"] for row in rows] == ["ttft_in512"], "the warm-up is not a result"
    assert (rows[0]["mean_input_tokens"], rows[0]["mean_output_tokens"]) == ("512.0", "128.0")


@pytest.mark.parametrize(
    ("data", "args", "problem"),
    [
        ({**COMPLETE, "completed": 18, "total_output_tokens": 2304}, [], "only 18 of 20 requests completed"),
        ({**COMPLETE, "failed": 2}, [], "2 requests failed"),
        ({**COMPLETE, "total_output_tokens": 640}, ["--expect-output-len", "128"], "32.0 output tokens per request"),
    ],
    ids=["incomplete", "failed", "short_outputs"],
)
def test_run_that_measured_the_wrong_thing_fails(tmp_path: Path, data: dict, args: list[str], problem: str) -> None:
    r = summarize(write_runs(tmp_path, conc_c4=data, conc_c1=COMPLETE), *args)
    assert r.returncode == 1
    assert f"INCOMPLETE: conc_c4: {problem}" in r.stderr
    assert "conc_c1" not in r.stderr


def test_missing_keys_warn_instead_of_failing(tmp_path: Path) -> None:
    r = summarize(write_runs(tmp_path, old_vllm={"completed": 20}), "--expect-output-len", "128")
    assert r.returncode == 0
    assert "completeness not checked" in r.stderr and "output length not checked" in r.stderr
