# Report 03: Following the prefix cache

**Week 3 gate passed on Duke on December 18, 2026.** All 27 measured trials
completed. The largest per-replica cache-share error was 0.63 percentage points
against the 5-point limit. Gateway CPU peaked at 34% of one core against the
70% limit. The original predictions were recorded on December 15. They come
from a simulator (`benchmarks/cache_sim.py`) that runs the gateway's real routing
code against a model of two vLLM engines.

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

Throughput is within 1% in this validation set, including the runs held out
from fitting. TTFT can be off by 60% when requests do not queue, because simulated
requests arrive in tighter waves than real ones. This gave us more confidence
in the simulator’s throughput estimates going into the routing comparison.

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

The Dec 18 uncached sweep (Slurm job `14304254`) completed 20 requests at each prompt length on one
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

All nine GPU-2 cells (Slurm job `14304258`) passed validation. The table uses the paired two-replica cells at concurrency 32. Each completed 640 requests of 512 input and 128 output tokens with prefix caching disabled. [Sanitized GPU-2 evidence](../../experiments/raw/20261218-114124-w3-release-fix/)

| Round | Round robin req/s | Least-request req/s | Least-request change | Round robin p95 TTFT | Least-request p95 TTFT | Sampled peak, both policies |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 11.924 | 11.920 | −0.04% | 597 ms | 484 ms | 32 |
| 2 | 12.035 | 11.998 | −0.31% | 564 ms | 476 ms | 32 |
| 3 | 12.142 | 12.019 | −1.01% | 575 ms | 488 ms | 32 |

Least-request throughput averaged 0.46% below round robin. The third pair missed the 1% prediction by 0.01 percentage points at full precision. Every sampled total stayed at or below 32, and p95 TTFT improved in each pair. The findings are consistent with eliminating stale reservations. The pre-fix comparison came from a separate job, and the one-second sampler measures the observed peak. The lifecycle test checks release before the final client write directly.

### GPU-3 smoke

The first smoke (Slurm job `14304256`) brought up both replicas and passed the repeated-prefix check. The JSONL benchmark then stopped because `vllm bench serve --dataset-name custom` imports pandas. An isolated dependency directory supplied pandas 3.1.2 for the retry and matrix. Both jobs used the same gateway and vLLM code revision and the existing NumPy 2.3.5. [Initial smoke evidence](../../experiments/raw/20261218-114124-w3-smoke/)

The retry (Slurm job `14305093`) completed all 80 requests at 3,264 input and 64 output tokens each. Each replica served 40 requests. The gateway predicted 49.346% and 46.798% cache hits per replica, while vLLM counted 49.412% and 47.059%. [Measured smoke evidence](../../experiments/raw/20261218-151143-w3-smoke/)

### GPU-3 matrix

Slurm job `14305127` completed in 1 hour 6 minutes on two RTX PRO 6000
Blackwell Max-Q GPUs. Source was pinned to `f515b3c` from PR #13. Both vLLM
0.34.0 replicas served Qwen3-8B in BF16 with 192,000 cache tokens each.
All 27 trials passed validation, with **43,200 completions, zero failures,
and no worker health transitions** during measured runs. Each trial recorded
1,600 routes at 3,264 input and 64 output tokens per request. The bring-up
showed repeat affinity, and the measured matrix recorded 164 load-based
diversions across the three prefix-aware workloads.
[Manifest](../../experiments/raw/20261218-152043-w3-prefix/manifest.json) · [All 27 results](../../experiments/raw/20261218-152043-w3-prefix/summary.csv) · [Sanitized run evidence](../../experiments/raw/20261218-152043-w3-prefix/)

Throughput and TTFT are arithmetic means of the three trial statistics. The
TTFT columns average each trial’s p50 and p95 time to first token. They are
percentiles of individual trials, with equal weight given to each trial.

| Workload | Policy | Requests/s [round range] | p50 TTFT | p95 TTFT |
| --- | --- | ---: | ---: | ---: |
| P1 | least-request | 22.51 [22.45–22.58] | 180 ms | 420 ms |
| | prefix-aware | 23.30 [23.12–23.44] | 102 ms | 560 ms |
| | prefix-hash | 20.62 [19.47–22.58] | 210 ms | 1,136 ms |
| P2 | least-request | 12.74 [12.66–12.87] | 809 ms | 1,695 ms |
| | prefix-aware | 20.01 [19.84–20.26] | 132 ms | 1,078 ms |
| | prefix-hash | 19.10 [16.85–20.41] | 201 ms | 1,206 ms |
| P3 | least-request | 17.55 [17.24–17.78] | 339 ms | 1,042 ms |
| | prefix-aware | 21.32 [21.17–21.40] | 98 ms | 634 ms |
| | prefix-hash | 16.86 [13.96–20.45] | 667 ms | 1,530 ms |

The routing counts below sum the three rounds for each policy and workload.
The three reason counts are for affinity, the load-gap override, and no
usable match. These counters are blank for least-request.
Prefix-hash records its fixed assignment as affinity even on a cache miss.

| Workload | Policy | Replica a / b | Affinity / load / no match |
| --- | --- | ---: | ---: |
| P1 | least-request | 2,400 / 2,400 | — |
| | prefix-aware | 2,418 / 2,382 | 4,704 / 36 / 60 |
| | prefix-hash | 2,080 / 2,720 | 4,800 / 0 / 0 |
| P2 | least-request | 2,400 / 2,400 | — |
| | prefix-aware | 2,408 / 2,392 | 4,460 / 97 / 243 |
| | prefix-hash | 2,160 / 2,640 | 4,800 / 0 / 0 |
| P3 | least-request | 2,416 / 2,384 | — |
| | prefix-aware | 2,421 / 2,379 | 4,505 / 31 / 264 |
| | prefix-hash | 3,152 / 1,648 | 4,800 / 0 / 0 |

### Cache and CPU checks

The predicted column divides total matched prompt bytes by total prompt bytes.
The counted column divides vLLM’s cache-hit tokens by queried tokens. Both
use counter deltas between the before and after snapshots. The worst-gap
column uses each of the six individual replica comparisons per condition,
with full-precision counter deltas.

| Workload | Policy | Predicted share | vLLM hit share | Largest replica gap |
| --- | --- | ---: | ---: | ---: |
| P1 | least-request | 91.36% | 91.76% | 0.47 pp |
| | prefix-aware | 91.84% | 92.24% | 0.58 pp |
| | prefix-hash | 92.54% | 92.94% | 0.60 pp |
| P2 | least-request | 61.46% | 61.38% | 0.27 pp |
| | prefix-aware | 86.93% | 87.37% | 0.53 pp |
| | prefix-hash | 88.76% | 89.25% | 0.62 pp |
| P3 | least-request | 80.12% | 80.37% | 0.58 pp |
| | prefix-aware | 87.89% | 88.27% | 0.61 pp |
| | prefix-hash | 88.45% | 88.80% | 0.63 pp |

All **54 of 54** pairs met the 5-percentage-point limit. The largest gap
was 0.627 points on replica b in P3 prefix-hash round 2, where the gateway
predicted 86.949% and vLLM counted 87.577%. The gateway estimated a lower
share in 48 of the 54 pairs. The agreement validates the average byte-based
estimate for these prompts and cache settings. Per-request cache accuracy
remains open because the snapshots aggregate requests.
[Per-replica columns for every round](../../experiments/raw/20261218-152043-w3-prefix/summary.csv) · [Counter snapshots](../../experiments/raw/20261218-152043-w3-prefix/routes/)

Gateway CPU peaked at **34% of one core**, in P1 prefix-aware rounds 1 and 3.
Across 2,883 one-second samples in the 27 measurement windows, pooled p95 was
30% and the highest individual trial p95 was 32%. All windows had samples.
The check uses the gateway process’s user and system CPU time and resolves
one-second intervals. [CPU samples and measurement windows](../../experiments/raw/20261218-152043-w3-prefix/)

### What the comparison shows

- **P1 was a throughput and tail-latency tradeoff.** Prefix-aware throughput
  was **3.47% higher** than least-request, just outside the original 3% band.
  Median TTFT improved by 44% while p95 rose by 33%. Least-request was already
  at 91.76% cache hits because 20 prefixes fit on either replica. Affinity
  added only 0.47 percentage points of hits. The tail moved in the predicted
  direction even with nearly even routing totals over the full trial.
- **P2 was the strongest case for routing by cache.** Prefix-aware throughput
  rose **57.03%**, with gains of 54.2–60.1% across the three paired rounds.
  That is close to the recalibrated 58% prediction and above the original 45%.
  The counted hit share went from 61.38% to 87.37% and p95 TTFT fell 36%.
  Eighty prefixes exceed one replica’s cache budget. Splitting prefixes
  across replicas can reduce duplication and eviction, consistent with the
  jump in hits. Prefix-hash beat prefix-aware in the evenly split first round
  by 2.34%, then fell 15.06% behind in round 2 when it sent 1,000 of 1,600
  requests to one replica. The three-round hash average was 4.58% lower.
- **P3 showed why load matters even with a high hit rate.** Prefix-aware
  throughput rose **21.46%** versus least-request, above the original 14%
  and calibrated 18% predictions. Its p95 TTFT fell 39%. Prefix-hash posted
  88.80% hits, the highest share in the workload, and averaged 20.91% less
  throughput than prefix-aware and 3.94% less than least-request. In its
  most skewed round, hash routed 1,264 of 1,600 requests to one replica
  and finished at 13.96 req/s. Prefix-aware routed 798 and 802 requests in
  the paired round and finished at 21.40 req/s.

All nine mean throughput values landed within 6% of the recalibrated simulator
estimates. Absolute tail latency was less predictable. For example, P2
least-request p95 was 1,695 ms versus the calibrated 995 ms. The results
support measuring cache hit share, load balance, and latency together. They
also show why the one-request prefill slope is a useful simulator input.
Prefill savings under concurrent batching need their own measurement.

This experiment covers two replicas, one engine configuration and prompt
format, 32 closed-loop clients, and three paired rounds. The gains describe
that operating point. Open-loop arrival rates, other prompt formats, and
other cache sizes may shift the balance between saved prefill and queueing.
