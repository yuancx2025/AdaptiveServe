"""Week 1 back-of-envelope numbers: KV-cache size and the decode bandwidth bound.

Run:  python learning/01_inference/kv_cache_math.py
      python learning/01_inference/kv_cache_math.py --model qwen3-0.6b --gpu-bw 768

Model shapes come from each model's Hugging Face config.json. Double-check
them against the pinned revision before quoting numbers in a report.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass

GiB = 1024**3
MiB = 1024**2


@dataclass(frozen=True)
class Model:
    name: str
    params_b: float  # total parameters, billions
    layers: int
    kv_heads: int  # GQA: KV heads, not query heads
    head_dim: int


MODELS = {
    "qwen3-0.6b": Model("Qwen3-0.6B", 0.6, 28, 8, 128),
    "qwen3-8b": Model("Qwen3-8B", 8.2, 36, 8, 128),
}

# Peak memory bandwidth in GB/s (decimal). RTX PRO 6000 Blackwell (all three
# editions, Max-Q included): 1792 GB/s per NVIDIA's spec sheet.
# RTX A6000: 768 GB/s.
DEFAULT_GPU_BW_GBPS = 1792


def kv_bytes_per_token(m: Model, dtype_bytes: int = 2) -> int:
    """K and V, for every layer, for every KV head."""
    return 2 * m.layers * m.kv_heads * m.head_dim * dtype_bytes


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="qwen3-8b", choices=sorted(MODELS))
    ap.add_argument("--gpu-bw", type=float, default=DEFAULT_GPU_BW_GBPS, help="GB/s")
    ap.add_argument("--gpu-mem-gib", type=float, default=94.97, help="memory visible to PyTorch")
    ap.add_argument("--mem-util", type=float, default=0.45, help="vLLM --gpu-memory-utilization")
    args = ap.parse_args()

    m = MODELS[args.model]
    weight_bytes = m.params_b * 1e9 * 2  # BF16
    per_tok = kv_bytes_per_token(m)

    print(f"== {m.name} (BF16)")
    print(f"weights:              {weight_bytes / GiB:6.1f} GiB")
    print(f"KV cache per token:   {per_tok / 1024:6.0f} KiB")
    for ctx in (512, 2048, 8192, 32768):
        print(f"KV for {ctx:>6} tokens: {ctx * per_tok / GiB:6.2f} GiB")

    budget = args.gpu_mem_gib * args.mem_util * GiB - weight_bytes
    if budget > 0:
        # Ignores activations and CUDA graph memory, so the real number from
        # the vLLM startup log ("KV cache size: N tokens") will be lower.
        print(f"\nKV budget at util={args.mem_util}: ~{budget / GiB:.1f} GiB "
              f"= ~{budget / per_tok:,.0f} tokens (upper bound; compare with the vLLM log)")

    # Decode at batch size 1 must stream every weight from memory once per
    # token, so memory bandwidth sets a floor on time per output token (TPOT).
    bw = args.gpu_bw * 1e9
    floor_s = weight_bytes / bw
    print(f"\n== Decode bandwidth bound at {args.gpu_bw:.0f} GB/s")
    print(f"batch=1 TPOT floor:   {floor_s * 1e3:6.2f} ms  (<= {1 / floor_s:,.0f} tok/s per sequence)")
    for batch, ctx in ((8, 2048), (32, 2048)):
        # With batching, weights are read once per step and shared; each
        # sequence adds its own KV reads.
        step = (weight_bytes + batch * ctx * per_tok) / bw
        print(f"batch={batch:<3} ctx={ctx}: step >= {step * 1e3:5.2f} ms "
              f"-> <= {batch / step:,.0f} tok/s total")

    print(
        "\nExercises:\n"
        "  1. The Dec 1 Qwen3-8B run saw ~15.7 ms between tokens with --enforce-eager.\n"
        "     How far is that from the floor, and what does eager mode (no CUDA graphs) cost?\n"
        "  2. The NIXL test moved exactly 70 MiB for a 587-token prompt on Qwen3-0.6B.\n"
        "     Run --model qwen3-0.6b: how many tokens' worth of KV is 70 MiB, and why\n"
        "     might that differ from 587 (block size, chat template, padding)?"
    )


if __name__ == "__main__":
    main()
