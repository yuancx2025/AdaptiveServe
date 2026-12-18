# Report 03: Following the prefix cache

**Status: prefill calibration measured. The full routing comparison is pending.** The
original predictions were recorded on December 15, 2026. They come from a simulator
(`benchmarks/cache_sim.py`) that runs the gateway's real routing code against
a model of two vLLM engines.

Two questions:

1. When does sending a request to the replica that has its prefix cached beat
   sending it to the least busy one?
2. Does the gateway know what is in vLLM's cache? It only remembers what it
   sent where ([0006](../decisions/0006-prefix-routing.md)).

## Setup

Same node, model and engine flags as [Report 02](02-distributed.md), with
prefix caching on. Each replica caches 192,000 tokens in 3,000 blocks of 64.

Every request has a 3,072-token prefix that it shares with others, a 192-token
suffix of its own, and 64 output tokens. A replica's cache holds about 62 such
prefixes. Each run sends 1,600 requests from 32 closed-loop clients, as many as
the two replicas can run at once.

| Workload | Prefixes | Popularity | What it tests |
| --- | ---: | --- | --- |
| P1 | 20 | equal | Control: they all fit in either replica |
| P2 | 80 | equal | They fit in two replicas, not in one |
| P3 | 80 | Zipf 1.1 | A few hot prefixes can overload their replica |

| Policy | Picks |
| --- | --- |
| `least-request` | the replica with the fewest requests in flight |
| `prefix-aware` | the longest cached prefix, unless that replica has at least 8 more requests in flight than the other |
| `prefix-hash` | a fixed replica per prefix, whatever its load (baseline without an index) |

There are three rounds. In each, all policies get the same prompts for a
workload, and the policy that goes first rotates. Before every run both caches
are emptied and the gateway restarts. Measured shares therefore include the
first use of each prefix, which always misses: the most P1, P2 and P3 can reach
is 93%, 89% and 89%.

Reproduce:

```bash
BRINGUP_ONLY=1 GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week3-prefix.sbatch w3-bringup
GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week3-prefix.sbatch
python benchmarks/summarize.py runs/<run>/results --expect-output-len 64 \
  --routes runs/<run>/routes --expected-runs runs/<run>/expected-results.csv
```

A run counts only if every request completed, no worker changed health, and
the gateway recorded no outcome other than `ok`.

## How far to trust the simulator

Its three constants come from one-replica runs on our GPU: time per output
token at concurrency 1 and 16, and 0.051 ms of prefill saved per cached token
(the [cache on/off pair](02-distributed.md#week-3-baseline-control-december-15)).
`python -m benchmarks.cache_sim validate` compares it with eight committed runs.
Runs marked * were used to fit it.

| Run | Output tok/s, GPU / simulated | p50 TTFT ms, GPU / simulated |
| --- | ---: | ---: |
| One replica, 1 client * | 62 / 62 | 45 / 45 |
| One replica, 16 clients * | 789 / 785 | 461 / 438 |
| One replica, 32 clients | 793 / 786 | 3,039 / 3,040 |
| One replica, 64 clients | 791 / 786 | 8,214 / 8,252 |
| Two replicas, 32 clients | 1,577 / 1,570 | 269 / 438 |
| Two replicas, 64 clients | 1,576 / 1,572 | 3,030 / 3,040 |
| Cache off, 16 clients * | 783 / 785 | 454 / 438 |
| Cache on, 16 clients * | 851 / 853 | 157 / 229 |

Throughput is within 1%, including in the runs it was not fitted to. TTFT can
be off by 60% when requests do not queue, because simulated requests arrive in
tighter waves than real ones. So trust the throughput predictions and the
direction of the TTFT predictions, not the TTFT values.

## Predictions

SIMULATED, mean of five seeds.

| Workload | Policy | Prompt tokens cached | Requests/s | p50 TTFT | p95 TTFT |
| --- | --- | ---: | ---: | ---: | ---: |
| P1 | least-request | 91.8% | 24.1 | 98 ms | 253 ms |
| | prefix-aware | 92.2% | 23.8 | 64 ms | 529 ms |
| | prefix-hash | 92.9% | 23.0 | 79 ms | 1,057 ms |
| P2 | least-request | 61.8% | 15.0 | 241 ms | 695 ms |
| | prefix-aware | 87.9% | 21.6 | 65 ms | 664 ms |
| | prefix-hash | 89.4% | 21.5 | 72 ms | 823 ms |
| P3 | least-request | 80.2% | 19.4 | 204 ms | 582 ms |
| | prefix-aware | 88.6% | 22.1 | 54 ms | 457 ms |
| | prefix-hash | 89.0% | 17.3 | 325 ms | 1,428 ms |

- **P1:** prefix-aware routing does not help. Throughput is within 3% of
  least-request, and p95 TTFT is worse, because affinity lets one replica go
  over 16 requests while the other has room.
- **P2:** prefix-aware routing raises throughput by about 45%. This is the case
  it exists for: least-request makes both replicas cache all 80 prefixes, and
  neither has room.
- **P3:** the gain shrinks to about 14%. The hot prefixes stay cached on both
  replicas under any policy.
- **Index or hash:** on P2 the hash does as well as the index. On P3 it is about
  22% slower than the index and slower than least-request, because it cannot
  move a hot prefix. If P3 does not show this, the index is not worth its
  complexity.
- **Predicted and counted hits** agree within 5 points on every replica in
  every run. The simulator cannot predict this one: it uses the same cache
  model on both sides.
- **If prefill costs more than measured** (0.081 ms per token), the P2 gain
  grows to about 65% and P3's to about 20%. The order of the policies on P2 and
  P3 stays the same, apart from near-ties.

The uncached prefill sweep (GPU-1 in the [plan](../plans/week3-prefix-routing.md))
checks the prefill cost first. At concurrency 1 the model expects a p50 TTFT of
about 45, 71, 123, 175 and 215 ms for 512, 1,024, 2,048, 3,072 and 3,840
prompt tokens. If the sweep disagrees, add a second prediction table here
before submitting the comparison, and keep this one.

## Calibration before the routing comparison

The Dec 18 uncached sweep completed 20 requests at each prompt length on one
RTX PRO 6000 Blackwell Max-Q. vLLM counted 0 hits over 222,720 queried tokens
across the job, which also included a warm-up and a 512-token throughput cell.

| Input tokens | Completions | Measured p50 TTFT | Measured p95 TTFT |
| ---: | ---: | ---: | ---: |
| 512 | 20 | 44.59 ms | 46.46 ms |
| 1,024 | 20 | 78.34 ms | 80.53 ms |
| 2,048 | 20 | 144.61 ms | 148.42 ms |
| 3,072 | 20 | 221.31 ms | 231.48 ms |
| 3,840 | 20 | 288.66 ms | 293.89 ms |

An ordinary least-squares fit of median TTFT to prompt length gives
**0.07256 ms/token** with a 3.19 ms intercept and R² of 0.997. That slope is
42% above the cache on/off estimate at 16 clients. The two measurements use
different concurrency and differ in what they estimate. The new slope is
above the plan's 0.03 ms/token sizing threshold, so the workloads stay as planned.

The following five-seed sensitivity predictions were recorded on Dec 18 before
submission of the full GPU-3 matrix. Only the simulator's prefill cost changed
(`python -m benchmarks.cache_sim predict --prefill-ms 0.07255599175021242 --seeds 5`).

| Workload | Policy | Prompt tokens cached | Requests/s | p50 TTFT | p95 TTFT |
| --- | --- | ---: | ---: | ---: | ---: |
| P1 | least-request | 91.8% | 22.49 | 126 ms | 346 ms |
| | prefix-aware | 92.1% | 22.34 | 79 ms | 615 ms |
| | prefix-hash | 92.9% | 21.66 | 97 ms | 1,068 ms |
| P2 | least-request | 61.8% | 12.48 | 329 ms | 995 ms |
| | prefix-aware | 87.7% | 19.67 | 78 ms | 832 ms |
| | prefix-hash | 89.4% | 19.81 | 87 ms | 949 ms |
| P3 | least-request | 80.3% | 17.16 | 284 ms | 808 ms |
| | prefix-aware | 88.4% | 20.23 | 62 ms | 670 ms |
| | prefix-hash | 89.0% | 16.03 | 419 ms | 1,608 ms |

With this calibration, prefix-aware throughput is about 58% above least-request
on P2 and 18% above it on P3. The P1 throughput difference remains under 1%,
with higher p95 TTFT for prefix-aware.

## Results

### GPU-1 and GPU-2

The five-point GPU-1 fit above uses the [sanitized prefill sweep](../../experiments/raw/20261218-114124-w3-prefill/). Its zero-hit control explains why the earlier cached length sweep understated the cost of long prompts. The slope measures time to first token at concurrency one. The 16-client cache on/off study measures a different operating point, where the engine can batch work across requests.

All nine GPU-2 cells passed validation. The table uses the paired two-replica cells at concurrency 32. Each completed 640 requests of 512 input and 128 output tokens with prefix caching disabled. [Sanitized GPU-2 evidence](../../experiments/raw/20261218-114124-w3-release-fix/)

| Round | Round robin req/s | Least-request req/s | Least-request change | Round robin p95 TTFT | Least-request p95 TTFT | Sampled peak, both policies |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 11.924 | 11.920 | −0.04% | 597 ms | 484 ms | 32 |
| 2 | 12.035 | 11.998 | −0.31% | 564 ms | 476 ms | 32 |
| 3 | 12.142 | 12.019 | −1.01% | 575 ms | 488 ms | 32 |

Least-request throughput averaged 0.46% below round robin. The third pair missed the 1% prediction by 0.01 percentage points at full precision. Every sampled total stayed at or below 32, and p95 TTFT improved in each pair. The findings are consistent with eliminating stale reservations. The pre-fix comparison came from a separate job, and the one-second sampler measures the observed peak. The lifecycle test checks release before the final client write directly.

### GPU-3 smoke

The first smoke brought up both replicas and passed the repeated-prefix check. The JSONL benchmark then stopped because `vllm bench serve --dataset-name custom` imports pandas. An isolated dependency directory supplied pandas 3.1.2 for the retry and matrix. Both jobs used the same gateway and vLLM code revision and the existing NumPy 2.3.5. [Initial smoke evidence](../../experiments/raw/20261218-114124-w3-smoke/)

The retry completed all 80 requests at 3,264 input and 64 output tokens each. Each replica served 40 requests. The gateway predicted 49.346% and 46.798% cache hits per replica, while vLLM counted 49.412% and 47.059%. [Measured smoke evidence](../../experiments/raw/20261218-151143-w3-smoke/)

### GPU-3 matrix

The GPU-3 comparison is pending.
