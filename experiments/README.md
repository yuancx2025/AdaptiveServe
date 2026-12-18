# Experiments

- `runs/` (repo root, gitignored): raw output straight from Slurm jobs, with
  logs, hostnames and paths. Never committed.
- `experiments/raw/<run>/`: sanitized copies made by `benchmarks/sanitize.py`.
  Committed. Each holds `manifest.json`, `results/*.json` from
  `vllm bench serve`, optional `gpu.csv` and `vllm-metrics-*.txt`, and
  `job.sbatch` (the exact script that ran).
- `experiments/analysis/`: derived tables regenerated from the sanitized runs.
- `experiments/figures/`: plots generated from `raw/` (Week 4 onwards).

Rules: one directory per run, never edited after it is committed; label mock
(CPU) runs as simulated; keep failed and negative runs too, with a note.
