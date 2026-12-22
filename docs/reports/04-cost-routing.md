# Report 04 — Cost-aware routing

**PASS** — 52/52 audited cells, 83,200/83,200 completed requests.

## Question and setup

Does reserving estimated prefill/decode work improve routing relative to request count and prefix locality? Two RTX PRO 6000 Blackwell Max-Q GPUs, Qwen3-8B, vLLM 0.34.0, 192k cache tokens per replica; α=0.1, βp=0.07256 and βd=1.27 ms/token. The simulator selected α on P2/P3 only before the main runs. See [preregistered predictions](04-preregistered-predictions.md). SLO 1,000 ms TTFT / 40 ms TPOT; 1,600 open-loop requests per cell; caches reset between cells. Goodput is successful SLO-meeting requests per full benchmark second.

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

The high-rate P2/P3 results support a modest improvement over the existing
prefix-aware policy, not a universal improvement over locality-aware
routing. The moderate P2 comparison is effectively neutral (one round).
P1 under open-loop arrivals did not reproduce Week 3's closed-loop
least-request advantage. The P4 control has essentially no reuse; balancing
estimated work without cache affinity did not improve goodput or p95 TTFT
relative to least-request or prefix-aware. The frozen P2/P3 alpha was not
retuned against either control.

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

Evidence: [principal](../../experiments/raw/w4-main-principal/),
[moderate](../../experiments/raw/w4-main-moderate/), and
[control retry](../../experiments/raw/w4-main-controls-retry/). Only files
allowlisted by the sanitizer are published; private raw logs, node
identifiers and partial timed-out control results are excluded. No GPU
rerun is needed to regenerate the report tables and figures.
