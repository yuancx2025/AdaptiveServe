"""Write manifest.json for a run: what ran, on what, with which versions.

Called by deploy/slurm/common.sh (write_manifest). It records no hostnames or
usernames, so the manifest can be committed after sanitize.py.

    python benchmarks/manifest.py --run-dir runs/X --experiment week1-baseline \
        --param seed=1 --param input_lens="128 512"
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
from importlib import metadata
from pathlib import Path

PACKAGES = ("vllm", "torch", "transformers", "nixl")
ENV_KEYS = ("MODEL", "MODEL_REVISION", "VLLM_ARGS", "VLLM_USE_FLASHINFER_SAMPLER", "NCCL_NET")


def run(cmd: list[str], cwd: Path | None = None) -> str:
    try:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def git_info(repo: Path) -> dict:
    return {
        "commit": run(["git", "rev-parse", "HEAD"], repo),
        "dirty": bool(run(["git", "status", "--porcelain"], repo)),
    }


def gpus() -> list[dict]:
    out = run([
        "nvidia-smi",
        "--query-gpu=name,memory.total,driver_version,compute_cap",
        "--format=csv,noheader,nounits",
    ])
    rows = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 4:
            rows.append({"name": parts[0], "memory_mib": parts[1], "driver": parts[2], "compute_cap": parts[3]})
    return rows


def versions() -> dict:
    out = {}
    for pkg in PACKAGES:
        try:
            out[pkg] = metadata.version(pkg)
        except metadata.PackageNotFoundError:
            out[pkg] = None
    out["python"] = run(["python", "--version"]).removeprefix("Python ")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-dir", required=True, type=Path)
    ap.add_argument("--experiment", required=True)
    ap.add_argument("--param", action="append", default=[], help="key=value, repeatable")
    args = ap.parse_args()

    repo = Path(os.environ.get("REPO_DIR", Path(__file__).resolve().parents[1]))
    params = dict(p.split("=", 1) for p in args.param)
    manifest = {
        "schema": 1,
        "experiment": args.experiment,
        "run": args.run_dir.name,
        "created_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "git": git_info(repo),
        "slurm": {
            "job_id": os.environ.get("SLURM_JOB_ID"),
            "gpus_allocated": os.environ.get("SLURM_GPUS_ON_NODE") or os.environ.get("CUDA_VISIBLE_DEVICES"),
        },
        "gpus": gpus(),
        "versions": versions(),
        "config": {k: os.environ.get(k) for k in ENV_KEYS},
        "params": params,
    }
    args.run_dir.mkdir(parents=True, exist_ok=True)
    path = args.run_dir / "manifest.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
