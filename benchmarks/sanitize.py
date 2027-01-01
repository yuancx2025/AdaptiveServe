"""Copy a run from runs/ (private, gitignored) to experiments/raw/ (committed).

What it does:
  * copies only data files: *.json, *.csv, metrics *.txt, job.sbatch,
    gpu-topology.txt;
    never server logs or slurm-*.out, which contain hostnames and paths;
    never the Prometheus recording (prometheus/), whose blocks have a meta.json;
  * drops JSON keys that can hold prompt or output text and Slurm job IDs;
  * keeps only the last line of each benchmark error: for a broken connection
    vLLM's client saves a whole Python traceback, with the cluster's paths;
  * replaces GPU UUIDs with stable per-run aliases for placement evidence;
  * replaces SCRUB_TERMS (from deploy/slurm/site.env or the environment),
    the current username, and home/scratch paths with placeholders;
  * refuses to overwrite an existing destination.

    python benchmarks/sanitize.py runs/20261204-101500-week1-baseline

Always skim the output with `git diff --cached` before committing.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DATA_SUFFIXES = {".json", ".csv"}
METRIC_FILES = re.compile(r"^vllm-metrics-.*\.txt$")
EXTRA_FILES = {"job.sbatch", "gpu-topology.txt"}
PRIVATE_KEYS = {
    "prompt", "prompts", "generated_texts", "texts", "input", "inputs", "output", "outputs", "messages", "job_id",
}
GPU_UUID = re.compile(r"GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
# A storage directory at any depth, with its parents and the name below it. Not
# a list of full roots: one directory can have two paths (a symlink and its target).
PATH_PATTERNS = [
    re.compile(r"/(?:[A-Za-z0-9._-]+/)*?(?:(?:home|Users|xtmp|scratch|work|tmp)/)+[A-Za-z0-9._-]+"),
]


def scrub_terms() -> list[str]:
    terms = []
    site = REPO / "deploy/slurm/site.env"
    raw = os.environ.get("SCRUB_TERMS", "")
    if not raw and site.exists():
        for line in site.read_text().splitlines():
            if line.startswith("SCRUB_TERMS="):
                raw = line.split("=", 1)[1].split("#", 1)[0].strip().strip('"')
    terms += [t.strip() for t in raw.split(",") if t.strip()]
    try:
        terms.append(getpass.getuser())
    except OSError:
        pass
    return sorted(set(terms), key=len, reverse=True)


def scrub_text(text: str, terms: list[str], gpu_aliases: dict[str, str]) -> str:
    text = GPU_UUID.sub(lambda m: gpu_aliases.setdefault(m[0].lower(), f"gpu-{len(gpu_aliases) + 1}"), text)
    for pat in PATH_PATTERNS:
        text = pat.sub("<path>", text)
    for term in terms:
        text = text.replace(term, "<redacted>")
    return text


def last_line(error):
    """The exception itself, without the traceback above it."""
    return error.strip().rpartition("\n")[2] if isinstance(error, str) else error


def drop_private_keys(obj):
    if isinstance(obj, dict):
        return {
            k: [last_line(e) for e in v] if k == "errors" and isinstance(v, list) else drop_private_keys(v)
            for k, v in obj.items()
            if k not in PRIVATE_KEYS
        }
    if isinstance(obj, list):
        return [drop_private_keys(v) for v in obj]
    return obj


def wanted(path: Path) -> bool:
    return path.suffix in DATA_SUFFIXES or bool(METRIC_FILES.match(path.name)) or path.name in EXTRA_FILES


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--dest-root", type=Path, default=REPO / "experiments/raw")
    args = ap.parse_args()

    src = args.run_dir.resolve()
    dest = args.dest_root / src.name
    if dest.exists():
        sys.exit(f"{dest} already exists; remove it first if you mean to replace it")

    terms = scrub_terms()
    gpu_aliases: dict[str, str] = {}
    copied, skipped = 0, 0
    for path in sorted(p for p in src.rglob("*") if p.is_file()):
        rel = path.relative_to(src)
        if rel.parts[0] == "prometheus" or not wanted(path):
            skipped += 1
            continue
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".json":
            try:
                data = drop_private_keys(json.loads(path.read_text()))
                out.write_text(scrub_text(json.dumps(data, indent=2), terms, gpu_aliases) + "\n")
            except json.JSONDecodeError:
                out.write_text(scrub_text(path.read_text(), terms, gpu_aliases))
        elif path.suffix in {".csv", ".txt", ".sbatch"}:
            out.write_text(scrub_text(path.read_text(), terms, gpu_aliases))
        else:
            shutil.copy2(path, out)
        copied += 1

    print(f"copied {copied} files to {dest} (skipped {skipped} logs/other files)")
    print("next: git add -p experiments/raw && git diff --cached   # read before committing")


if __name__ == "__main__":
    main()
