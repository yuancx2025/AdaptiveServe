# 01: Inference fundamentals

Week 1 learning area: prefill vs. decode, KV-cache sizing, and why decode is
bound by memory bandwidth.

- `kv_cache_math.py`: KV bytes per token, KV budget at a given
  `--gpu-memory-utilization`, and the batch-1 TPOT floor from memory bandwidth.
  Ends with two exercises tied to the Dec 1 GPU test numbers.

Add notebooks or scripts here as you go (for example a tiny generation loop
with a manual KV cache). Write conclusions in `docs/reports/01-baseline.md`.
