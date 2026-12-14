import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "benchmarks" / "sanitize.py"


def test_sanitize_retains_placement_evidence_without_private_identifiers(tmp_path) -> None:
    run = tmp_path / "session"
    run.mkdir()
    a, b = "GPU-12345678-1234-5678-abcd-0123456789ab", "GPU-abcd1234-1234-5678-abcd-0123456789ab"
    (run / "manifest.json").write_text(json.dumps({"slurm": {"job_id": "123"}, "prompt": "private text"}))
    (run / "placement.csv").write_text(f"worker,gpu_uuid\nreplica-a,{a}\nreplica-b,{b}\n")
    (run / "gpu.csv").write_text(f"gpu_uuid,host\n{b},example.private\n{a},example.private\n")
    (run / "gateway.log").write_text("raw log")
    dest = tmp_path / "public"
    subprocess.run(
        [sys.executable, str(SCRIPT), str(run), "--dest-root", str(dest)],
        env={**os.environ, "SCRUB_TERMS": "example.private"},
        check=True,
        capture_output=True,
    )
    saved = dest / run.name
    assert json.loads((saved / "manifest.json").read_text()) == {"slurm": {}}
    assert (saved / "gpu.csv").read_text().splitlines()[1:] == ["gpu-1,<redacted>", "gpu-2,<redacted>"]
    assert (saved / "placement.csv").read_text().splitlines()[1:] == ["replica-a,gpu-2", "replica-b,gpu-1"]
    assert not (saved / "gateway.log").exists()
