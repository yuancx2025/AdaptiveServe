# Report 04 — Cost-aware routing

**PASS** — 52/52 audited cells, 83,200/83,200 completed requests.

## Question and setup

Does reserving estimated prefill/decode work improve routing relative to request count and prefix locality? Two RTX PRO 6000 Blackwell Max-Q GPUs, Qwen3-8B, vLLM 0.34.0, 192k cache tokens per replica; α=0.1, βp=0.07256 and βd=1.27 ms/token. The simulator selected α on P2/P3 only before the main runs. See [preregistered predictions](04-preregistered-predictions.md). SLO 1,000 ms TTFT / 40 ms TPOT; 1,600 open-loop requests per cell; caches reset between cells. Goodput is successful SLO-meeting requests per full benchmark second.

The [GPU-4 pilot](../../experiments/raw/week4-pilot/manifest.json) already ran
at α=0.1, before the preregistration formally chose that value. The pilot
tested no other α, so it could not have favored one. The stated reason for 0.1
is the simulator sweep on P2 and P3.

## Gate audit

All three included allocations ended with Slurm state `COMPLETED` and exit
code `0:0`. The original three-hour controls allocation timed out; its
partial results are excluded. The P1/P4 controls were retried with the same
frozen experiment settings and a six-hour wall-time limit. Neither the
principal nor the moderate measurements were repeated.

| Included allocation | Cells | State | Exit code | Elapsed |
|---|---:|---|---|---:|
| Principal P2/P3 | 24 | COMPLETED | 0:0 | 1:17:02 |
| Moderate P2 | 4 | COMPLETED | 0:0 | 0:18:25 |
| P1/P4 controls retry | 24 | COMPLETED | 0:0 | 2:02:40 |

Peak gateway CPU: 30.00% of one core. Maximum per-replica cache gap: 0.67 pp. Maximum observed paired relative send-time deviation vs reference policy: 3.06 ms. No speedup is required. The validator also checked cell identity, frozen
manifest parameters and predictions, completed requests, per-replica route
and cache counters, zero reserved work before/after each cell, cache resets,
health transitions, CPU sampling, and paired arrivals. It reported zero
errors and zero warnings. [Validation JSON](week4/validation.json) ·
[Individual-cell CSV](week4/main-summary.csv) · [Aggregate CSV](week4/aggregate.csv).
Separate CPU verification on the frozen checkout passed 311 regression tests,
the smoke test and ten representative mock-backed live feature drives; the
32 KiB routing-duration p99 was 0.684 ms.
[CPU and live verification](week4/cpu-verification.md).

## Measured individual rounds

| Workload | Offered | Policy | Round | Achieved req/s | Achieved/offered | Client span/offer window | Hit % | p50 TTFT ms | p95 TTFT ms | p95 TPOT ms | Goodput req/s | Good % | Peak CPU % | Completed | Failed |
|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| P1 | 13 | cost-aware | 1 | 12.88 | 0.991 | 0.999 | 92.9 | 75.5 | 103.9 | 18.2 | 12.86 | 99.8 | 26.0 | 1600 | 0 |
| P1 | 13 | cost-aware | 2 | 12.88 | 0.991 | 0.998 | 92.9 | 76.8 | 117.8 | 18.1 | 12.85 | 99.8 | 26.0 | 1600 | 0 |
| P1 | 13 | cost-aware | 3 | 12.88 | 0.991 | 1.000 | 92.9 | 76.4 | 102.9 | 18.0 | 12.87 | 99.9 | 25.0 | 1600 | 0 |
| P1 | 13 | least-request | 1 | 12.89 | 0.991 | 0.999 | 91.8 | 75.1 | 541.7 | 20.0 | 12.47 | 96.8 | 27.0 | 1600 | 0 |
| P1 | 13 | least-request | 2 | 12.88 | 0.991 | 0.998 | 91.8 | 75.8 | 597.1 | 22.5 | 12.36 | 95.9 | 30.0 | 1600 | 0 |
| P1 | 13 | least-request | 3 | 12.88 | 0.991 | 1.000 | 91.8 | 75.9 | 276.4 | 21.9 | 12.60 | 97.8 | 26.0 | 1600 | 0 |
| P1 | 13 | prefix-aware | 1 | 12.89 | 0.991 | 0.999 | 92.6 | 74.6 | 104.7 | 18.4 | 12.85 | 99.7 | 27.0 | 1600 | 0 |
| P1 | 13 | prefix-aware | 2 | 12.88 | 0.991 | 0.998 | 92.5 | 76.5 | 158.6 | 18.6 | 12.84 | 99.7 | 28.0 | 1600 | 0 |
| P1 | 13 | prefix-aware | 3 | 12.88 | 0.991 | 1.000 | 92.5 | 76.1 | 104.8 | 18.2 | 12.85 | 99.8 | 26.0 | 1600 | 0 |
| P1 | 13 | round-robin | 1 | 12.88 | 0.991 | 0.999 | 91.8 | 75.1 | 393.6 | 21.1 | 12.54 | 97.4 | 29.0 | 1600 | 0 |
| P1 | 13 | round-robin | 2 | 12.88 | 0.991 | 0.998 | 91.8 | 76.2 | 579.7 | 22.4 | 12.36 | 96.0 | 28.0 | 1600 | 0 |
| P1 | 13 | round-robin | 3 | 12.88 | 0.991 | 1.000 | 91.8 | 76.1 | 376.8 | 21.2 | 12.57 | 97.6 | 27.0 | 1600 | 0 |
| P2 | 8 | cost-aware | 1 | 7.96 | 0.995 | 0.999 | 89.4 | 74.4 | 262.3 | 24.0 | 7.71 | 96.9 | 22.0 | 1600 | 0 |
| P2 | 8 | least-request | 1 | 7.96 | 0.995 | 0.999 | 60.9 | 160.8 | 801.0 | 45.4 | 7.36 | 92.6 | 20.0 | 1600 | 0 |
| P2 | 8 | prefix-aware | 1 | 7.96 | 0.995 | 0.999 | 89.2 | 74.4 | 263.6 | 23.5 | 7.71 | 96.9 | 20.0 | 1600 | 0 |
| P2 | 8 | round-robin | 1 | 7.96 | 0.995 | 0.999 | 63.0 | 94.1 | 691.9 | 40.8 | 7.44 | 93.5 | 22.0 | 1600 | 0 |
| P2 | 13 | cost-aware | 1 | 12.88 | 0.991 | 0.999 | 89.4 | 78.7 | 2368.3 | 30.3 | 11.35 | 88.1 | 27.0 | 1600 | 0 |
| P2 | 13 | cost-aware | 2 | 12.89 | 0.991 | 0.999 | 89.4 | 78.7 | 1342.8 | 35.2 | 11.73 | 91.0 | 28.0 | 1600 | 0 |
| P2 | 13 | cost-aware | 3 | 12.88 | 0.991 | 0.999 | 89.4 | 78.9 | 2060.0 | 35.9 | 11.28 | 87.6 | 28.0 | 1600 | 0 |
| P2 | 13 | least-request | 1 | 12.44 | 0.957 | 0.999 | 60.0 | 4157.9 | 5918.9 | 46.8 | 0.00 | 0.0 | 28.0 | 1600 | 0 |
| P2 | 13 | least-request | 2 | 12.79 | 0.984 | 0.999 | 60.7 | 3855.1 | 5240.8 | 49.2 | 1.14 | 8.9 | 27.0 | 1600 | 0 |
| P2 | 13 | least-request | 3 | 12.59 | 0.968 | 0.999 | 60.3 | 4788.0 | 5971.1 | 47.3 | 0.00 | 0.0 | 29.0 | 1600 | 0 |
| P2 | 13 | prefix-aware | 1 | 12.88 | 0.991 | 0.999 | 88.4 | 78.6 | 2550.0 | 33.5 | 11.21 | 87.0 | 27.0 | 1600 | 0 |
| P2 | 13 | prefix-aware | 2 | 12.88 | 0.991 | 0.999 | 88.7 | 78.5 | 1514.8 | 35.4 | 11.73 | 91.1 | 26.0 | 1600 | 0 |
| P2 | 13 | prefix-aware | 3 | 12.88 | 0.991 | 0.999 | 88.2 | 79.7 | 2031.2 | 36.0 | 11.19 | 86.8 | 27.0 | 1600 | 0 |
| P2 | 13 | round-robin | 1 | 12.87 | 0.990 | 0.999 | 62.3 | 2180.3 | 4988.7 | 45.9 | 2.47 | 19.2 | 28.0 | 1600 | 0 |
| P2 | 13 | round-robin | 2 | 12.71 | 0.977 | 0.999 | 60.4 | 3077.4 | 5267.8 | 49.8 | 0.32 | 2.5 | 25.0 | 1600 | 0 |
| P2 | 13 | round-robin | 3 | 12.66 | 0.974 | 0.999 | 60.9 | 4964.9 | 7010.7 | 47.0 | 0.00 | 0.0 | 30.0 | 1600 | 0 |
| P3 | 13 | cost-aware | 1 | 12.88 | 0.991 | 1.000 | 89.1 | 77.5 | 293.8 | 25.1 | 12.86 | 99.8 | 26.0 | 1600 | 0 |
| P3 | 13 | cost-aware | 2 | 12.88 | 0.991 | 1.000 | 89.3 | 79.0 | 270.5 | 23.7 | 12.87 | 99.9 | 24.0 | 1600 | 0 |
| P3 | 13 | cost-aware | 3 | 12.89 | 0.991 | 1.000 | 88.9 | 78.2 | 286.3 | 24.4 | 12.81 | 99.4 | 23.0 | 1600 | 0 |
| P3 | 13 | least-request | 1 | 12.88 | 0.991 | 1.000 | 80.3 | 81.6 | 515.8 | 34.5 | 12.57 | 97.6 | 28.0 | 1600 | 0 |
| P3 | 13 | least-request | 2 | 12.88 | 0.991 | 1.000 | 79.7 | 83.2 | 460.0 | 32.0 | 12.58 | 97.7 | 23.0 | 1600 | 0 |
| P3 | 13 | least-request | 3 | 12.87 | 0.990 | 1.000 | 80.1 | 82.0 | 625.9 | 32.0 | 12.37 | 96.1 | 26.0 | 1600 | 0 |
| P3 | 13 | prefix-aware | 1 | 12.89 | 0.991 | 1.000 | 88.9 | 77.4 | 325.4 | 25.9 | 12.83 | 99.6 | 26.0 | 1600 | 0 |
| P3 | 13 | prefix-aware | 2 | 12.88 | 0.991 | 1.000 | 88.8 | 78.9 | 282.9 | 26.6 | 12.82 | 99.5 | 25.0 | 1600 | 0 |
| P3 | 13 | prefix-aware | 3 | 12.88 | 0.991 | 1.000 | 88.3 | 78.3 | 285.8 | 24.6 | 12.78 | 99.2 | 25.0 | 1600 | 0 |
| P3 | 13 | round-robin | 1 | 12.88 | 0.991 | 1.000 | 80.7 | 81.8 | 642.4 | 33.1 | 12.47 | 96.8 | 28.0 | 1600 | 0 |
| P3 | 13 | round-robin | 2 | 12.89 | 0.991 | 1.000 | 79.9 | 82.2 | 502.6 | 35.5 | 12.37 | 96.0 | 26.0 | 1600 | 0 |
| P3 | 13 | round-robin | 3 | 12.88 | 0.991 | 1.000 | 80.5 | 81.8 | 901.3 | 32.9 | 12.27 | 95.2 | 28.0 | 1600 | 0 |
| P4 | 5 | cost-aware | 1 | 4.88 | 0.977 | 0.999 | 0.0 | 1642.5 | 4611.1 | 26.8 | 2.02 | 41.4 | 26.0 | 1600 | 0 |
| P4 | 5 | cost-aware | 2 | 4.82 | 0.965 | 1.000 | 0.1 | 1736.6 | 5173.1 | 27.3 | 1.63 | 33.7 | 27.0 | 1600 | 0 |
| P4 | 5 | cost-aware | 3 | 4.90 | 0.980 | 1.000 | 0.1 | 1428.3 | 3351.3 | 27.0 | 1.91 | 38.9 | 26.0 | 1600 | 0 |
| P4 | 5 | least-request | 1 | 4.90 | 0.980 | 0.999 | 0.0 | 1402.4 | 4379.1 | 26.9 | 2.11 | 43.0 | 26.0 | 1600 | 0 |
| P4 | 5 | least-request | 2 | 4.83 | 0.966 | 1.000 | 0.0 | 1597.6 | 4882.1 | 27.2 | 1.84 | 38.1 | 26.0 | 1600 | 0 |
| P4 | 5 | least-request | 3 | 4.89 | 0.979 | 1.000 | 0.0 | 1259.6 | 3240.1 | 26.9 | 2.04 | 41.7 | 26.0 | 1600 | 0 |
| P4 | 5 | prefix-aware | 1 | 4.90 | 0.979 | 0.999 | 0.0 | 1452.8 | 4436.0 | 27.2 | 2.12 | 43.4 | 27.0 | 1600 | 0 |
| P4 | 5 | prefix-aware | 2 | 4.83 | 0.966 | 1.000 | 0.1 | 1562.8 | 4865.8 | 27.5 | 1.79 | 37.1 | 28.0 | 1600 | 0 |
| P4 | 5 | prefix-aware | 3 | 4.90 | 0.981 | 1.000 | 0.1 | 1317.0 | 3266.9 | 27.0 | 2.00 | 40.9 | 26.0 | 1600 | 0 |
| P4 | 5 | round-robin | 1 | 4.90 | 0.979 | 0.999 | 0.0 | 1754.5 | 5474.5 | 26.6 | 1.93 | 39.4 | 28.0 | 1600 | 0 |
| P4 | 5 | round-robin | 2 | 4.80 | 0.960 | 1.000 | 0.1 | 1950.1 | 5735.8 | 27.2 | 1.55 | 32.3 | 30.0 | 1600 | 0 |
| P4 | 5 | round-robin | 3 | 4.90 | 0.980 | 1.000 | 0.0 | 1455.6 | 3584.1 | 27.2 | 1.84 | 37.5 | 30.0 | 1600 | 0 |

## Measured versus simulated

Means of per-round statistics, not pooled percentiles. SIMULATED values are frozen; GPU values are measured.

| Workload | Rate | Policy | Rounds | GPU hit % | SIM hit % | GPU req/s | SIM req/s | GPU p95 TTFT ms | SIM p95 TTFT ms | GPU goodput | SIM goodput |
|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| P2 | 13 | round-robin | 3 | 61.2 | 61.9 | 12.75 | 12.34 | 5755.7 | 7538.1 | 0.93 | 0.91 |
| P2 | 13 | least-request | 3 | 60.4 | 61.7 | 12.61 | 12.47 | 5710.3 | 7181.4 | 0.38 | 0.03 |
| P2 | 13 | prefix-aware | 3 | 88.4 | 88.2 | 12.88 | 12.83 | 2032.0 | 1739.4 | 11.37 | 11.38 |
| P2 | 13 | cost-aware | 3 | 89.4 | 89.4 | 12.88 | 12.83 | 1923.7 | 1646.4 | 11.45 | 11.55 |
| P3 | 13 | round-robin | 3 | 80.4 | 80.3 | 12.88 | 12.83 | 682.1 | 1063.2 | 12.37 | 11.81 |
| P3 | 13 | least-request | 3 | 80.0 | 80.5 | 12.88 | 12.83 | 533.9 | 1104.7 | 12.51 | 11.79 |
| P3 | 13 | prefix-aware | 3 | 88.7 | 88.4 | 12.88 | 12.83 | 298.0 | 408.1 | 12.81 | 12.57 |
| P3 | 13 | cost-aware | 3 | 89.1 | 89.0 | 12.88 | 12.83 | 283.5 | 327.6 | 12.84 | 12.67 |
| P2 | 8 | round-robin | 1 | 63.0 | 61.9 | 7.96 | 7.79 | 691.9 | 668.8 | 7.44 | 7.00 |
| P2 | 8 | least-request | 1 | 60.9 | 61.3 | 7.96 | 7.79 | 801.0 | 758.1 | 7.36 | 7.03 |
| P2 | 8 | prefix-aware | 1 | 89.2 | 88.9 | 7.96 | 7.80 | 263.6 | 266.8 | 7.71 | 7.57 |
| P2 | 8 | cost-aware | 1 | 89.4 | 89.3 | 7.96 | 7.80 | 262.3 | 265.8 | 7.71 | 7.58 |
| P1 | 13 | round-robin | 3 | 91.8 | 91.8 | 12.88 | 12.83 | 450.0 | 189.2 | 12.49 | 12.49 |
| P1 | 13 | least-request | 3 | 91.8 | 91.8 | 12.88 | 12.83 | 471.7 | 186.4 | 12.48 | 12.46 |
| P1 | 13 | prefix-aware | 3 | 92.6 | 92.5 | 12.88 | 12.83 | 122.7 | 78.1 | 12.85 | 12.78 |
| P1 | 13 | cost-aware | 3 | 92.9 | 92.9 | 12.88 | 12.83 | 108.2 | 119.5 | 12.86 | 12.77 |
| P4 | 5 | round-robin | 3 | 0.0 | 0.0 | 4.87 | 4.61 | 4931.4 | 17371.7 | 1.77 | 0.34 |
| P4 | 5 | least-request | 3 | 0.0 | 0.0 | 4.87 | 4.63 | 4167.1 | 16894.2 | 1.99 | 0.30 |
| P4 | 5 | prefix-aware | 3 | 0.0 | 0.0 | 4.88 | 4.63 | 4189.5 | 16894.2 | 1.97 | 0.30 |
| P4 | 5 | cost-aware | 3 | 0.1 | 0.0 | 4.87 | 4.63 | 4378.5 | 16818.8 | 1.85 | 0.30 |

## Comparison and controls

- P2 @ 13/s: cost-aware vs prefix-aware: p95 TTFT -5.3%; goodput +0.08 req/s; hit share +0.98 pp.
- P2 @ 13/s: cost-aware vs least-request: p95 TTFT -66.3%; goodput +11.07 req/s; hit share +29.06 pp.
- P3 @ 13/s: cost-aware vs prefix-aware: p95 TTFT -4.9%; goodput +0.03 req/s; hit share +0.46 pp.
- P3 @ 13/s: cost-aware vs least-request: p95 TTFT -46.9%; goodput +0.34 req/s; hit share +9.07 pp.
- P2 @ 8/s: cost-aware vs prefix-aware: p95 TTFT -0.5%; goodput +0.01 req/s; hit share +0.18 pp.
- P2 @ 8/s: cost-aware vs least-request: p95 TTFT -67.3%; goodput +0.35 req/s; hit share +28.52 pp.
- P1 @ 13/s: cost-aware vs prefix-aware: p95 TTFT -11.8%; goodput +0.01 req/s; hit share +0.35 pp.
- P1 @ 13/s: cost-aware vs least-request: p95 TTFT -77.1%; goodput +0.38 req/s; hit share +1.16 pp.
- P4 @ 5/s: cost-aware vs prefix-aware: p95 TTFT +4.5%; goodput -0.12 req/s; hit share +0.01 pp.
- P4 @ 5/s: cost-aware vs least-request: p95 TTFT +5.1%; goodput -0.14 req/s; hit share +0.06 pp.

### What these results support

Every statement in this section is about the preregistered full-run metrics.
The per-round values are in the
[paired table](week4/post-hoc.md#policies-paired-by-round).

- **Prefix affinity pays on P2 and P3.** Prefix-aware and cost-aware beat
  least-request on p95 TTFT, goodput and cache hits in every round.
- **Cost-aware and prefix-aware are not separable on tail latency.** The 5.3%
  (P2) and 4.9% (P3) lower means come from two of three rounds. P2's paired
  differences are -7.1%, -11.4% and +1.4%, and P3's are -9.7%, -4.4% and +0.2%.
  Two policies that perform the same would split at least 2 to 1 in a given
  one's favor half the time.
- **Two small differences do repeat in all three rounds.** Cost-aware has more
  cache hits, by 0.98 pp on P2 and 0.46 pp on P3. Its P3 goodput is higher by
  0.02 to 0.05 req/s out of about 12.8. P2 goodput is mixed (+0.14, -0.01 and
  +0.09 req/s).
- **Moderate P2 is neutral.** It has one round.
- **P1's full-run gap is a cold-start gap.** Cost-aware's p95 is 77.1% below
  least-request's over the full run. After the warm-up the order reverses, as
  the [P1 analysis](#p1-reverses-after-the-warm-up) shows.
- **P4 is a consistent loss for cost-aware.** Against least-request, p95 TTFT
  is worse in all three rounds (+5.3%, +6.0% and +3.4%), and so is goodput
  (-0.08, -0.21 and -0.14 req/s). It also loses to prefix-aware in all three
  rounds on both metrics. P4 has almost no reuse, so this is the control that
  isolates balancing by estimated work.

Three rounds are few. A difference with the same sign in all three is
consistent, not proven. The frozen α was not retuned against any of these
results.

## Post-hoc analyses

**None of this section was preregistered.** It explains the full-run results
above and does not replace them. The cutoffs were chosen after seeing the data,
so a run with a measurement window fixed in advance would be needed to confirm
the steady-state numbers. Every number comes from the generated
[post-hoc tables](week4/post-hoc.md) and the
[per-cell CSV](week4/post-hoc-cells.csv).

### The full-run p95 mostly measures the cold start

Each cell starts with empty caches, by design, and lasts about two minutes at
13 req/s. The first request for each prefix computes the whole prefix, so a
queue builds while the caches fill. A p95 over 1,600 requests is set by the
slowest 80, and on P2 at 13 req/s that queue supplies more than 80.

Mean of the rounds' p95 TTFT (ms), for all requests and for those sent at
least 30 s after the first:

| Workload | Requests | round-robin | least-request | prefix-aware | cost-aware |
|---|---|---:|---:|---:|---:|
| P2 @ 13 | full run | 5,756 | 5,710 | 2,032 | 1,924 |
| P2 @ 13 | after 30 s | 5,243 | 5,449 | 103 | 99 |
| P3 @ 13 | full run | 682 | 534 | 298 | 284 |
| P3 @ 13 | after 30 s | 343 | 308 | 175 | 169 |
| P2 @ 8 | full run | 692 | 801 | 264 | 262 |
| P2 @ 8 | after 30 s | 362 | 484 | 87 | 87 |
| P1 @ 13 | full run | 450 | 472 | 123 | 108 |
| P1 @ 13 | after 30 s | 85 | 85 | 95 | 94 |
| P4 @ 5 | full run | 4,931 | 4,167 | 4,190 | 4,379 |
| P4 @ 5 | after 30 s | 4,987 | 4,245 | 4,246 | 4,432 |

- On P2 at 13 req/s, prefix-aware and cost-aware sent every request slower
  than 1 s in the first 17 s, in all three rounds. After 30 s both sit near
  100 ms, and their goodput is equal at 12.78 req/s.
- Round robin and least-request do not recover on P2 at 13 req/s. Their p95
  stays above 5 s, so their overload is not a cold-start effect.
- The [cutoff table](week4/post-hoc.md#p95-ttft-ms-at-each-cutoff) shows that
  the choice of 30 s matters little on P2 and P1. For any cutoff between 15 and
  60 s, the two cache policies stay within 98 to 134 ms on P2 at 13 req/s.
- P3 is still settling at 60 s (139 ms for prefix-aware and 107 ms for
  cost-aware), so it has no steady-state number here.
- P4 has almost no reuse, and its p95 does not fall after 30 s.

After 30 s, cost-aware and prefix-aware remain inseparable: +0.5%, -3.7% and
-7.1% on P2, and +1.5%, -6.4% and -3.1% on P3.

### P1 reverses after the warm-up

Least-request and round robin compute each of P1's 20 prefixes on both
replicas, so they pay for about twice as many cold prefills. All of their
requests slower than 300 ms were sent in the first 8 s (for least-request 90 of
90, 98 of 98 and 76 of 76).

After 30 s, least-request has the lower p95: 85 ms against 95 ms for
prefix-aware and 94 ms for cost-aware. Prefix-aware is worse than
least-request in all three rounds (+11.3%, +13.1% and +8.8%), and so is
cost-aware (+9.4%, +11.9% and +9.5%). The order is the same at every cutoff
from 15 to 60 s. Week 3's closed-loop P1 result had the same direction and a
larger gap, with prefix-aware's p95 33% above least-request's
([Report 03](03-prefix-routing.md)).

The gap is about 10 ms. It does not make affinity a bad choice on P1, and
affinity wins by far more on P2 and P3.

### Cost-aware almost never weighed load against a cached prefix

The route snapshots count the requests each policy diverted from the replica
with the longest cached prefix because that replica was busier:

| Workload | Prefix-aware (gap 8), each round | Cost-aware (α=0.1), each round |
|---|---:|---:|
| P2 @ 13 | 18, 12, 20 | 0, 0, 0 |
| P3 @ 13 | 4, 5, 3 | 1, 0, 0 |
| P2 @ 8 | 3 | 0 |
| P1 @ 13 | 5, 7, 7 | 0, 1, 0 |

Cost-aware diverted 2 of its 16,000 requests on P1 to P3. A cached prefix
saves 222.9 ms-equivalent, and each queued cache hit adds only 9.5, so
cost-aware leaves a cached replica only when it holds about 23 more requests
than the other one. After the warm-up, the two replicas together held about 15
requests at 13 req/s.

So on these workloads cost-aware ran as "follow the cache". Load still decided
where to place the 20 to 87 requests per cell that had no cached prefix, as it
does under prefix-aware. On P2, skipping the diversions explains the extra
cache hits: 16.7 diversions of 3,072 prefix tokens, out of 1,600 requests of
3,264 tokens, are 0.98 pp.

This experiment therefore compared "almost never leave the cache" with "leave
at a gap of 8" on requests of one size. It did not test whether weighing
estimated work against a cached prefix helps. That needs a workload where
leaving the cache can pay.

### P4's loss shows at every output length

Cost-aware's p95 TTFT is above least-request's in every output-length band.
Mean of rounds, in ms:

| Policy | 64–191 tokens | 192–319 tokens | 320–448 tokens |
|---|---:|---:|---:|
| least-request | 4,171 | 4,124 | 4,188 |
| cost-aware | 4,345 | 4,403 | 4,409 |

Its median TTFT is also higher in 10, 9 and 11 of the 11 thirty-second windows
of rounds 1, 2 and 3. In round 1 those medians move between about 230 and
4,500 ms, and both policies peak in the same window, because they receive the
same bursts. A queue carries over from one window to the next, so the windows
are not independent evidence.

**Hypothesis, not tested:** the ledger overstates the load of requests that are
mostly done. It keeps a request's full prefill reserved after the prefill has
finished, and its full `max_tokens` until the last token. On P4 that could
misjudge which replica is less busy more often than a plain request count does.
[ADR 0007](../decisions/0007-cost-aware-routing.md) lists the overstatement as
a known limit.

## Figures

![ttft.svg](week4/ttft.svg)
![goodput.svg](week4/goodput.svg)
![p3-reserved-work.svg](week4/p3-reserved-work.svg)
![p4-output-bands.svg](week4/p4-output-bands.svg)

## Limits and reproduction

Single model, hardware class and engine configuration; only three high/control repetitions and one moderate repetition. The simulator approximates scheduling and per-token costs; it is not a calibrated absolute tail predictor. P4 uses random mixed input/output lengths, not a realistic correlated dataset. Compare relative send-time deviations rather than assuming measured send timestamps are identical. Achieved rate includes drain; offered rate is not throughput. Negative comparisons are valid measurements; do not reinterpret the gate as a speedup requirement.

Checkout `527f7dd786b548c14699196ab756d91796cf74c0`, use `deploy/slurm/week4-cost.sbatch` and the frozen preregistration. The sanitized run directories contain manifest, expected-results, events, per-request latency/timing arrays, before/after route snapshots, workload metadata and CPU samples. Recreate with `benchmarks/week4_report.py`.


### Reproduce the audit from the committed evidence

Run from the repository root using the report generator and the frozen
predictions. The measured implementation is the pinned commit above;
the publication commit adds evidence and documentation.

```bash
python benchmarks/week4_report.py \
  experiments/raw/w4-main-principal \
  experiments/raw/w4-main-moderate \
  experiments/raw/w4-main-controls-retry \
  --output runs/week4-audit \
  --predictions-dir experiments/predictions/week4 \
  --job-status docs/reports/week4/gate-states.txt \
  --commit 527f7dd786b548c14699196ab756d91796cf74c0
```

Add `--warmup-seconds 30` to also write the post-hoc tables. It changes none of
the other outputs. `tests/unit/test_week4_report.py` regenerates the committed
tables from this evidence and compares them.

Evidence: [principal](../../experiments/raw/w4-main-principal/),
[moderate](../../experiments/raw/w4-main-moderate/), and
[control retry](../../experiments/raw/w4-main-controls-retry/). Only files
allowlisted by the sanitizer are published; private raw logs, node
identifiers and partial timed-out control results are excluded. No GPU
rerun is needed to regenerate the report tables and figures.
