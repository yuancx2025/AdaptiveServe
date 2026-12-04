# Environment notes

Sanitized summary of the Dec 1, 2026 GPU test report (the full report stays
outside the repo because it contains cluster hostnames, usernames and job IDs).

## Hardware and software

- GPU: RTX PRO 6000 Blackwell Max-Q, 97,887 MiB in nvidia-smi, 94.97 GiB visible
  to PyTorch, compute capability 12.0, 1792 GB/s peak memory bandwidth.
- Driver 595.84, advertises CUDA 13.2.
- AdaptiveServe env: Python 3.12.16, vLLM 0.34.0, PyTorch 2.14.0+cu130 (conda).
- Second GPU type available: RTX A6000 (used for the two-worker NIXL test).

## What passed

- FP32 and BF16 matmul on one GPU; two GPUs on one node with peer access (PCIe, PHB).
- Two-process NCCL all_reduce, same node, socket transport.
- Offline generation with Qwen3-0.6B.
- HTTP streaming with Qwen3-8B: TTFT 429 ms on the first request, then ~40 ms;
  ~15.7 ms between tokens with `--enforce-eager`. Three requests only, so this
  is not yet a baseline.
- Prefill → decode KV handoff with NIXL on two A6000s: 70 MiB in 70.8 ms, zero failures.

## What failed, and the workaround

| Problem | Workaround |
|---|---|
| CUDA 12.9 setup couldn't resolve the PyTorch 2.14 wheel | use CUDA 13.0 wheels |
| FlashInfer JIT: missing `cuda_runtime.h` | `--attention-backend TRITON_ATTN`, `VLLM_USE_FLASHINFER_SAMPLER=0`, `--disable-flashinfer-autotune` |
| NCCL picked RoCE and segfaulted | `NCCL_IB_DISABLE=1 NCCL_NET=Socket NCCL_SOCKET_IFNAME=lo` (same node only) |
| Cold start: ~128 s download + ~220 s loading shards from shared storage | persistent `HF_HOME` on permitted scratch storage; allow 30 min in `wait_health` |

## Still unverified

- Cross-node transport (UCX path for NIXL, multi-node NCCL).
- A controlled 8B baseline with warmup separated from measurement.
- CUDA graphs (runs so far used `--enforce-eager`).
