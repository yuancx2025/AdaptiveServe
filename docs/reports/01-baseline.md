# Report 01: Single-GPU vLLM baseline

Status: template, fill in after `deploy/slurm/week1-baseline.sbatch` runs.

## Setup

- Model / revision:
- GPU / driver / vLLM / PyTorch: (copy from the run's `manifest.json`)
- vLLM flags:
- Workload: random dataset, output length fixed with `--ignore-eos`, seed:
- Run directory: `experiments/raw/<run>/`

## 1. TTFT vs. prompt length (concurrency 1)

| Input tokens | p50 TTFT (ms) | p95 TTFT (ms) | p50 TPOT (ms) |
|---|---|---|---|
| 128 | | | |
| 512 | | | |
| 1024 | | | |
| 2048 | | | |
| 3072 | | | |

What to look for: TTFT is prefill, which is compute-bound and should grow
roughly linearly with prompt length. TPOT should barely move.

## 2. Concurrency sweep (512 in / 128 out)

| Concurrency | Output tok/s | p50 TTFT | p95 TTFT | p50 TPOT |
|---|---|---|---|---|
| 1 | | | | |
| 2 | | | | |
| 4 | | | | |
| 8 | | | | |
| 16 | | | | |

## 3. Memory

- Weights: ~15.3 GiB (BF16). KV cache: 144 KiB/token.
- KV capacity reported in the vLLM log at `--gpu-memory-utilization 0.45`:
- Peak VRAM in `gpu.csv`:

## 4. Why decode is memory-bandwidth bound

(Your explanation. Starting point: at batch 1, each output token reads all
~16.4 GB of weights once, and 16.4 GB ÷ 1792 GB/s ≈ 9.2 ms is the floor on
TPOT. Compare it with the measured TPOT. Then explain why batching raises
total throughput almost for free until KV reads and compute catch up. See
`learning/01_inference/kv_cache_math.py`.)

## Limitations

- Single run per point; variability not yet measured.
- `--enforce-eager` (no CUDA graphs).
