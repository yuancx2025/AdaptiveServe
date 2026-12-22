# Week 4 — preregistered design and predictions (Dec 20, 2026)

**Status: SIMULATED predictions, frozen before any GPU-5 run.** The prior Duke
GPU-4 pilot is measured hardware evidence; it is not the principal experiment.

## Pilot and fixed choices

The pilot on two distinct RTX PRO 6000 Blackwell Max-Q GPUs, Qwen3-8B BF16,
vLLM 0.34.0, 192,000 KV tokens per replica, ran 24 cells × 400 requests:
9,600 completed, zero failures. The bring-up smoke also completed eight
32-request cells. All paired request length sequences matched and the largest
observed deviation in relative send times was 2.30 ms. No health transitions,
zero reserved work before/after, maximum gateway CPU 34% of a core,
maximum per-replica cache estimate gap 0.52 percentage points.
[Sanitized pilot summary and validation](../../experiments/raw/week4-pilot/).

Freeze the principal rate at **13 req/s**: 85% of the pilot prefix-aware peak
achieved rate of approximately 15.21 req/s at offered 16. This is an
interpolation, not a measured pilot point. Use 8 req/s for moderate P2
(the lowest tested rate), 5 req/s for P4 (near the observed knee). The
short 400-request pilot includes drain time, so strict achieved/offered
≥0.98 was not established for all policies at 8; report that uncertainty
rather than asserting stability. The 1,600-request main runs test it.
Freeze TTFT ≤1,000 ms and TPOT ≤40 ms; goodput counts requests meeting both
and divides by full benchmark duration. Same arrival schedule and prompts
within each workload/rate/round, Poisson burstiness 1, no concurrency cap.

| Workload | Shape | Offered req/s | Rounds | Requests per policy/round |
|---|---|---:|---:|---:|
| P2 | 80 uniformly sampled shared prefixes | 13 | 3 | 1,600 |
| P3 | 80 shared prefixes, Zipf 1.1 | 13 | 3 | 1,600 |
| P2 moderate | same as P2 | 8 | 1 | 1,600 |
| P1 control | 20 uniformly sampled shared prefixes | 13 | 3 | 1,600 |
| P4 control | random input 2048, output 256, both varied ±75% | 5 | 3 | 1,600 |

P1–P3: 3072 prefix + 192 suffix tokens, output 64. P4: no shared prefixes.
Four policies: round-robin, least-request, prefix-aware (load gap 8),
cost-aware. Cost parameters α=0.1, βp=0.07256 ms/token, βd=1.27 ms/token;
bytes/token measured for each workload and round, default output 256.
Base seed 1: real workload seeds are 1 + 1000×round + workload offset
(100, 200, 300, 400). Simulator seeds 1–3 (moderate 1). Policies rotate order
each round. Reset both prefix caches before each cell, warm gateway, snapshot
before and after, collect CPU and route samples. PRE-1 confirmed seeded
arrival schedule, `--goodput ttft:1000 tpot:40` / `request_goodput`,
random lengths, pandas in the benchmark overlay; P5 is not in this matrix.

Total: 52 cells, 83,200 requests. To keep the tested harness unchanged,
submit principal (24), moderate (4), and controls (24) as three sequential
two-GPU allocations instead of the planned two; a CPU collector follows.

## α choice

[Full sweep (SIMULATED)](../../experiments/predictions/week4/alpha-sweep.csv).
At 13 req/s, mean of three rounds' p95 TTFT (ms):

| α | P2 | P3 |
|---:|---:|---:|
| 0.1 | 1646 | 328 |
| 0.2 | 1723 | 402 |
| 0.3 | 2075 | 453 |
| 0.5 | 2391 | 489 |
| 1.0 | 3355 | 618 |

Select 0.1 because it minimizes p95 TTFT on **both P2 and P3**. No P1 or
P4 result used to tune α.

## Frozen predictions

All values here are **SIMULATED**, not GPU measurements. CSVs retain full
precision, seed counts, hit share, achieved throughput, TTFT, TPOT and goodput:
[high rate](../../experiments/predictions/week4/high-rate.csv),
[moderate](../../experiments/predictions/week4/moderate-rate.csv),
[P4](../../experiments/predictions/week4/p4-control.csv).

### P1, 13.0 req/s

| Policy | Hit % | Achieved req/s | p50 TTFT ms | p95 TTFT ms | Goodput req/s | Good % |
|---|---:|---:|---:|---:|---:|---:|
| round-robin | 91.8 | 12.83 | 42 | 189 | 12.49 | 97.3 |
| least-request | 91.8 | 12.83 | 43 | 186 | 12.46 | 97.1 |
| prefix-aware | 92.5 | 12.83 | 43 | 78 | 12.78 | 99.5 |
| cost-aware | 92.9 | 12.83 | 44 | 120 | 12.77 | 99.5 |

### P2, 13.0 req/s

| Policy | Hit % | Achieved req/s | p50 TTFT ms | p95 TTFT ms | Goodput req/s | Good % |
|---|---:|---:|---:|---:|---:|---:|
| round-robin | 61.9 | 12.34 | 4566 | 7538 | 0.91 | 7.4 |
| least-request | 61.7 | 12.47 | 4648 | 7181 | 0.03 | 0.2 |
| prefix-aware | 88.2 | 12.83 | 46 | 1739 | 11.38 | 88.6 |
| cost-aware | 89.4 | 12.83 | 45 | 1646 | 11.55 | 89.9 |

### P3, 13.0 req/s

| Policy | Hit % | Achieved req/s | p50 TTFT ms | p95 TTFT ms | Goodput req/s | Good % |
|---|---:|---:|---:|---:|---:|---:|
| round-robin | 80.3 | 12.83 | 46 | 1063 | 11.81 | 92.0 |
| least-request | 80.5 | 12.83 | 47 | 1105 | 11.79 | 91.8 |
| prefix-aware | 88.4 | 12.83 | 45 | 408 | 12.57 | 97.9 |
| cost-aware | 89.0 | 12.83 | 45 | 328 | 12.67 | 98.7 |

### P2, 8.0 req/s

| Policy | Hit % | Achieved req/s | p50 TTFT ms | p95 TTFT ms | Goodput req/s | Good % |
|---|---:|---:|---:|---:|---:|---:|
| round-robin | 61.9 | 7.79 | 89 | 669 | 7.00 | 89.8 |
| least-request | 61.3 | 7.79 | 137 | 758 | 7.03 | 90.2 |
| prefix-aware | 88.9 | 7.80 | 43 | 267 | 7.57 | 97.1 |
| cost-aware | 89.3 | 7.80 | 43 | 266 | 7.58 | 97.2 |

### P4, 5.0 req/s

| Policy | Hit % | Achieved req/s | p50 TTFT ms | p95 TTFT ms | Goodput req/s | Good % |
|---|---:|---:|---:|---:|---:|---:|
| round-robin | 0.0 | 4.61 | 10828 | 17372 | 0.34 | 7.4 |
| least-request | 0.0 | 4.63 | 10963 | 16894 | 0.30 | 6.6 |
| prefix-aware | 0.0 | 4.63 | 10963 | 16894 | 0.30 | 6.6 |
| cost-aware | 0.0 | 4.63 | 10996 | 16819 | 0.30 | 6.6 |

## Hypotheses and interpretation

* P2/P3 at high rate: cost-aware should remain near prefix-aware or improve
  its tail (predicted P2 −5.3%, P3 −19.6% p95), with nearly the same or
  slightly higher hit and goodput. RR/LR predicted substantially worse on P2.
* At moderate P2, little differential from prefix-aware.
* P1 held-out: cost-aware predicts worse p95 than prefix-aware but better
  than least-request, not a universal tail improvement; report the sign.
* P4 held-out: near-null relative to least-request. The simulated absolute
  tail is much worse than in the short pilot, which could reflect sustained
  overload or imperfect model assumptions. Do not tune against the main runs.

Simulator rank rather than absolute latency is the purpose: Week 3's
throughput was within 6% but TTFT was up to 60% off. Model assumes fixed
per-token costs and approximates batching, does not replicate the real
scheduler's interference, and approximates cache occupancy. Real and
simulated request sequences are independently generated; only the four real
policies are paired exactly. Report achieved/offered, measured client send
span and relative start-time deviations, all individual rounds, then
unweighted mean of round statistics (not pooled percentiles). Distinguish
arrival schedule from actual send times; flag deviations above 100 ms as
a pairing warning. Evaluate results even if slower. Gate requires complete
matrix, no request failures/transitions, zero ledgers before/after, cache
estimates within five percentage points on every replica and peak CPU below
70% of a core. No speedup is required.
