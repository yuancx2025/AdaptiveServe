import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "benchmarks" / "sanitize.py"


def sanitize(run: Path, dest: Path, scrub_terms: str = "") -> Path:
    subprocess.run(
        [sys.executable, str(SCRIPT), str(run), "--dest-root", str(dest)],
        env={**os.environ, "SCRUB_TERMS": scrub_terms},
        check=True,
        capture_output=True,
    )
    return dest / run.name


def test_sanitize_retains_placement_evidence_without_private_identifiers(tmp_path) -> None:
    run = tmp_path / "session"
    run.mkdir()
    a, b = "GPU-12345678-1234-5678-abcd-0123456789ab", "GPU-abcd1234-1234-5678-abcd-0123456789ab"
    (run / "manifest.json").write_text(json.dumps({"slurm": {"job_id": "123"}, "prompt": "private text"}))
    (run / "placement.csv").write_text(f"worker,gpu_uuid\nreplica-a,{a}\nreplica-b,{b}\n")
    (run / "gpu.csv").write_text(f"gpu_uuid,host\n{b},example.private\n{a},example.private\n")
    (run / "gateway.log").write_text("raw log")
    saved = sanitize(run, tmp_path / "public", scrub_terms="example.private")
    assert json.loads((saved / "manifest.json").read_text()) == {"slurm": {}}
    assert (saved / "gpu.csv").read_text().splitlines()[1:] == ["gpu-1,<redacted>", "gpu-2,<redacted>"]
    assert (saved / "placement.csv").read_text().splitlines()[1:] == ["replica-a,gpu-2", "replica-b,gpu-1"]
    assert not (saved / "gateway.log").exists()


def test_sanitize_leaves_the_prometheus_recording_out(tmp_path) -> None:
    run = tmp_path / "session"
    block = run / "prometheus" / "01KCXYZ"
    block.mkdir(parents=True)
    (block / "meta.json").write_text(json.dumps({"ulid": "01KCXYZ"}))
    (run / "events.csv").write_text("unix_time,event,detail\n")
    saved = sanitize(run, tmp_path / "public")
    assert [p.name for p in saved.rglob("*")] == ["events.csv"]


def test_sanitize_keeps_only_the_last_line_of_an_error(tmp_path) -> None:
    """vLLM's client saves the traceback of a broken connection, with every path in it."""
    traceback = (
        'Traceback (most recent call last):\n  File "/opt/cluster/envs/vllm/lib/python3.12/site-packages/vllm/x.py", '
        "line 7, in f\n    raise e\naiohttp.client_exceptions.ClientPayloadError: Response payload is not completed\n"
    )
    run = tmp_path / "session"
    (run / "results").mkdir(parents=True)
    errors = ["", "Too Many Requests", traceback]
    (run / "results" / "cell.json").write_text(json.dumps({"completed": 1, "errors": errors}))
    text = (sanitize(run, tmp_path / "public") / "results" / "cell.json").read_text()
    assert json.loads(text)["errors"] == [
        "",
        "Too Many Requests",
        "aiohttp.client_exceptions.ClientPayloadError: Response payload is not completed",
    ]
    assert "/opt/cluster" not in text


def test_sanitize_keeps_every_manifest_param_the_jobs_write(tmp_path) -> None:
    # sanitize.py drops keys that can hold prompt text, such as "prompts". A
    # job parameter with one of those names would vanish from the manifest.
    scripts = (p.read_text() for p in (REPO / "deploy" / "slurm").iterdir() if p.suffix in {".sh", ".sbatch"})
    names = set(re.findall(r"--param ([a-z0-9_]+)=", "".join(scripts)))
    assert names
    run = tmp_path / "session"
    run.mkdir()
    (run / "manifest.json").write_text(json.dumps({"params": dict.fromkeys(names, "1")}))
    saved = sanitize(run, tmp_path / "public")
    assert json.loads((saved / "manifest.json").read_text())["params"].keys() == names
