from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

COMMON = Path(__file__).parents[2] / "deploy/slurm/common.sh"


@pytest.mark.parametrize("job", ["1234567", None], ids=["slurm-job", "no-slurm"])
def test_ports_come_from_the_job_id_or_the_shell(tmp_path, job: str | None) -> None:
    (tmp_path / "ss").write_text("#!/bin/sh\n")  # nothing listens; macOS has no ss
    (tmp_path / "ss").chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "REPO_DIR": "x", "RUN_DIR": "x"}
    if job:
        env["SLURM_JOB_ID"] = job
    script = f'source "{COMMON}"; job_ports; echo $$ $GW_PORT $PORT_A $PORT_B'
    out = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True).stdout
    pid, gateway, a, b = map(int, out.split())
    base = 20000 + (int(job) if job else pid) % 1200 * 10
    assert (gateway, a, b) == (base, base + 1, base + 2)
