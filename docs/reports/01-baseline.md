# Report 01: Single-GPU vLLM baseline

Status: template, fill in after `deploy/slurm/week1-baseline.sbatch` runs.

## Setup

- Model / revision:
- GPU / driver / vLLM / PyTorch: (copy from the run's `manifest.json`)
- vLLM flags:
- Workload: random dataset, output length fixed with `--ignore-eos`, a
  different seed per run (base seed: )
- Run directory: `experiments/raw/<run>/`

## 0. Did each run measure what it was meant to?

`python benchmarks/summarize.py experiments/raw/<run>/results --expect-output-len 128`
exits 1 and names any run that lost requests or produced the wrong output
length. A run listed in `failed-runs.json` did not finish at all.

- Runs with completed < num_prompts: (none / list)
- Mean input tokens per request vs. the requested length (re-tokenization can
  shift it slightly): (from summary.csv)
- Prefix-cache hits during the job (`vllm-metrics-prefix-cache.txt`, end
  minus start; should be ≈ 0):

## 1. TTFT vs. prompt length (concurrency 1)

| Input tokens | p50 TTFT (ms) | p95 TTFT (ms) | p50 TPOT (ms) |
|---|---|---|---|
| 128 | | | |
| 512 | | | |
| 1024 | | | |
| 2048 | | | |
| 3072 | | | |

What to look for: at concurrency 1 there is no queueing, so TTFT is mostly
prefill, plus fixed per-request costs (tokenization, scheduling, the first
decode step, HTTP) that matter most at short prompts. Prefill is
compute-bound: the matrix multiplications grow linearly with prompt length
and attention grows quadratically, which stays a small term at these
lengths. TPOT should rise
only slightly with context: each decode step reads all the weights (~16.4 GB)
plus the prompt's KV cache, which at 3072 tokens is 3072 × 144 KiB ≈ 0.45 GB,
about 3% more.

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
- TTFT is measured at the client, so it includes HTTP and the first decode
  step, not prefill alone.
- `--enforce-eager` (no CUDA graphs).
