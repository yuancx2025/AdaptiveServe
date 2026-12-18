# Report 01: Single-GPU vLLM baseline

**Completed on Duke CS Slurm on December 13, 2026.** All five prompt lengths
and five concurrency levels completed. The measured sweeps served 720
requests and generated 92,160 tokens with zero reported failures. The
10-request warmup also passed and is excluded from the tables.

At concurrency 1, increasing the prompt from 128 to 3,072 tokens raised
median time to first token from 38.25 to 102.98 ms. At a fixed 512-token
prompt, raising concurrency from 1 to 16 increased aggregate output
throughput from 63.37 to 869.98 tokens/s and raised p95 time to first token
from 40.05 to 246.00 ms.

## Setup

- Benchmark source revision `6e21637b6b3fc2d70be71fe37338eb5b46ebcd25`, using
  [the Week 1 batch script](../../deploy/slurm/week1-baseline.sbatch).
- `Qwen/Qwen3-8B` revision `b968826d9c46dd6066d109eabc6255188de91218`, BF16,
  on one NVIDIA RTX PRO 6000 Blackwell Max-Q. The driver was 595.84.
- vLLM 0.34.0, PyTorch 2.14.0+cu130, Python 3.12.16, Transformers 5.22.2.
- Eager execution, Triton attention, native sampler, a 4,096-token context
  limit, at most 16 sequences, and GPU memory utilization set to 0.45.
- The load generator sent synthetic prompts directly to vLLM's
  `/v1/completions` endpoint with seed 2. Each measured request generated
  128 tokens with `--ignore-eos`. The client kept up to the specified number
  of requests in flight.
- The server took 80 seconds to become healthy. The measured cases took
  423.4 seconds in total. The launcher reached its pass marker 11 minutes
  26 seconds after startup. Raw JSON, the manifest, metrics, logs, and
  one-second GPU samples are in the [sanitized run folder](../../experiments/raw/week1-baseline/).

TTFT is time to first token measured at the client. TPOT is the per-request
average time per output token after the first token, summarized here at
p50. End-to-end latency runs through response completion. Output throughput
counts generated tokens across all requests. [vLLM benchmark metrics](https://docs.vllm.ai/en/v0.34.0/api/vllm/benchmarks/serve/)

## 1. Prompt length at concurrency 1

| Input tokens | Requests | p50 TTFT (ms) | p95 TTFT (ms) | p50 TPOT (ms) | p95 end-to-end (s) | Output tokens/s |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 128 | 20 | 38.25 | 40.34 | 15.74 | 2.076 | 62.72 |
| 512 | 20 | 40.55 | 42.58 | 15.58 | 2.112 | 62.58 |
| 1024 | 20 | 49.65 | 51.92 | 15.65 | 2.103 | 62.44 |
| 2048 | 20 | 91.15 | 92.21 | 15.54 | 2.103 | 61.79 |
| 3072 | 20 | 102.98 | 105.27 | 15.56 | 2.138 | 61.27 |

Median TTFT increased 2.69× from the shortest to longest prompt, consistent
with more prefill work before generation can start. Median TPOT stayed
within 15.54–15.74 ms and output throughput fell 2.3%. At this output length,
generating 128 tokens accounted for most of the roughly 2-second response
time, so the first-token delay had a smaller effect on total throughput.

## 2. Concurrency at 512 input tokens and 128 output tokens

| Concurrency | Requests | p50 TTFT (ms) | p95 TTFT (ms) | p50 TPOT (ms) | p95 end-to-end (s) | Output tokens/s |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 20 | 39.35 | 40.05 | 15.56 | 2.047 | 63.37 |
| 2 | 40 | 50.63 | 82.29 | 16.48 | 2.183 | 119.21 |
| 4 | 80 | 61.36 | 139.85 | 16.15 | 2.190 | 239.36 |
| 8 | 160 | 69.45 | 241.75 | 16.41 | 2.321 | 462.79 |
| 16 | 320 | 108.89 | 246.00 | 17.53 | 2.586 | 869.98 |

Concurrency 16 delivered 13.73× the aggregate throughput of concurrency 1.
The p95 first-token wait grew 6.14× and p95 end-to-end latency increased
26.3%. From concurrency 8 to 16, throughput still increased 88.0%. The
largest tested concurrency was also the configured sequence limit.

## 3. Memory

- vLLM reported 15.27 GiB for model loading and 26.56 GiB available for
  the KV cache, with capacity for 192,000 tokens.
- Peak device memory usage was 43,938 MiB (42.91 GiB) across 682 one-second
  samples.
- The BF16 KV cache estimate is 144 KiB per token across 36 layers, with eight
  KV heads per layer and head dimension 128. [KV cache calculation](../../learning/01_inference/kv_cache_math.py)

## 4. Why batching increases decode throughput

An idealized batch-one decode step that reads roughly 16.4 GB of BF16 weights
at the GPU's advertised peak of 1,792 GB/s takes about 9.2 ms for that weight
read. The measured p50 TPOT at concurrency 1 with 512 input tokens was
15.56 ms. Peak bandwidth is a hardware specification, and the measured TPOT
also reflects kernel execution, KV reads, and serving overhead. Measuring
achieved memory bandwidth requires hardware memory-traffic counters. [Qwen3-8B model card](https://huggingface.co/Qwen/Qwen3-8B#model-overview) · [NVIDIA GPU specifications](https://www.nvidia.com/en-us/products/workstations/professional-desktop-gpus/rtx-pro-6000-max-q/)

Continuous batching lets multiple sequences share weight reads in a decode
step. This helps explain why aggregate output throughput rose much faster
than the time to decode each token changed. At higher concurrency the client
saw wider first-token latency tails.

## Limitations

- The prefix cache was active and recorded 218,816 hits across 455,680
  queried tokens (48.0%) over the run, including warmup. The cases reused one
  server and the same seed, so the observed first-token delays reflect both
  prefill work and cache reuse.
- **The prompt-length table is not an uncached prefill curve** (added December
  15). With one seed, each prompt began with the previous row's prompt, which
  was still cached: the 3,072-token requests had about 2,048 tokens cached.
  Replaying prompts this way would give 219,520 hits, and vLLM counted 218,816.
  Do not use this table to size prefill.
- Each point was run once. The prompt-length p95 values have 20 observations
  per point. The workload uses synthetic prompts and a fixed output length.
- The test covers stock vLLM in eager mode on one GPU. Its measurements apply
  to this closed-loop workload and engine configuration.
