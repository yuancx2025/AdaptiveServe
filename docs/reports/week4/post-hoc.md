# Week 4 post-hoc tables

**Post-hoc: none of this was preregistered.** It explains the full-run results in [Report 04](../04-cost-routing.md) and does not replace them. Written by `benchmarks/week4_report.py --warmup-seconds 30`. Do not edit by hand.

Means are means of per-round statistics. A cutoff keeps the requests sent at least that long after the first one, and goodput divides by the run time after it. Every cell at every cutoff is in [post-hoc-cells.csv](post-hoc-cells.csv).

## Full run against after 30 s

| p95 TTFT (ms) | Requests | round-robin | least-request | prefix-aware | cost-aware |
|---|---|---|---|---|---|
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

| Goodput (req/s) | Requests | round-robin | least-request | prefix-aware | cost-aware |
|---|---|---|---|---|---|
| P2 @ 13 | full run | 0.93 | 0.38 | 11.37 | 11.45 |
| P2 @ 13 | after 30 s | 1.22 | 0.50 | 12.78 | 12.78 |
| P3 @ 13 | full run | 12.37 | 12.51 | 12.81 | 12.84 |
| P3 @ 13 | after 30 s | 12.91 | 12.92 | 12.93 | 12.93 |
| P2 @ 8 | full run | 7.44 | 7.36 | 7.71 | 7.71 |
| P2 @ 8 | after 30 s | 7.89 | 7.85 | 7.94 | 7.94 |
| P1 @ 13 | full run | 12.49 | 12.48 | 12.85 | 12.86 |
| P1 @ 13 | after 30 s | 12.86 | 12.86 | 12.87 | 12.86 |
| P4 @ 5 | full run | 1.77 | 1.99 | 1.97 | 1.85 |
| P4 @ 5 | after 30 s | 1.53 | 1.78 | 1.75 | 1.62 |

## Slow requests sent in the first 30 s

Each round: sent before the cutoff / all slow requests (send time of the last slow one).

| TTFT > 300 ms | round-robin | least-request | prefix-aware | cost-aware |
|---|---|---|---|---|
| P2 @ 13 | 398/1429 (122.7 s); 378/1580 (122.9 s); 399/1598 (123.0 s) | 398/1598 (123.0 s); 378/1548 (123.0 s); 399/1598 (123.0 s) | 229/229 (22.0 s); 160/169 (116.9 s); 240/241 (42.5 s) | 207/207 (16.5 s); 156/159 (42.4 s); 220/220 (21.3 s) |
| P3 @ 13 | 140/221 (116.8 s); 84/192 (122.0 s); 163/226 (117.0 s) | 139/189 (119.9 s); 82/161 (122.3 s); 141/210 (117.5 s) | 87/90 (119.9 s); 53/59 (95.5 s); 61/63 (96.0 s) | 76/77 (80.5 s); 38/45 (95.5 s); 58/68 (101.7 s) |
| P2 @ 8 | 104/215 (195.0 s) | 112/315 (195.3 s) | 58/58 (17.0 s) | 62/62 (16.9 s) |
| P1 @ 13 | 89/89 (7.5 s); 99/99 (7.9 s); 89/89 (7.9 s) | 90/90 (7.2 s); 98/98 (7.7 s); 76/76 (7.9 s) | 29/29 (3.2 s); 31/33 (111.2 s); 20/20 (7.9 s) | 28/29 (120.2 s); 28/28 (4.5 s); 16/16 (3.5 s) |
| P4 @ 5 | 34/1155 (319.6 s); 7/1278 (319.9 s); 88/1310 (317.6 s) | 38/1167 (319.6 s); 9/1260 (319.9 s); 79/1270 (320.0 s) | 36/1153 (319.6 s); 10/1242 (319.9 s); 84/1312 (318.8 s) | 42/1210 (319.6 s); 22/1290 (319.9 s); 89/1333 (318.1 s) |

| TTFT > 1000 ms | round-robin | least-request | prefix-aware | cost-aware |
|---|---|---|---|---|
| P2 @ 13 | 385/1241 (121.5 s); 356/1512 (122.9 s); 386/1585 (123.0 s) | 385/1585 (123.0 s); 356/1397 (122.9 s); 386/1585 (123.0 s) | 192/192 (16.5 s); 101/101 (12.6 s); 189/189 (16.6 s) | 177/177 (14.9 s); 101/101 (11.5 s); 175/175 (15.9 s) |
| P3 @ 13 | 21/22 (62.2 s); 20/21 (46.1 s); 64/64 (14.7 s) | 24/24 (21.7 s); 1/1 (5.0 s); 41/41 (8.3 s) | 3/3 (2.5 s); 1/1 (5.0 s); 2/2 (0.9 s) | 1/1 (2.2 s); 0/0; 2/2 (0.9 s) |
| P2 @ 8 | 56/56 (10.7 s) | 64/64 (11.3 s) | 17/17 (7.1 s) | 19/19 (5.4 s) |
| P1 @ 13 | 25/25 (5.4 s); 46/46 (6.8 s); 20/20 (5.8 s) | 31/31 (5.6 s); 46/46 (6.8 s); 18/18 (5.0 s) | 0/0; 1/1 (3.2 s); 0/0 | 0/0; 1/1 (3.9 s); 0/0 |
| P4 @ 5 | 6/970 (319.6 s); 0/1083 (319.9 s); 46/1000 (316.3 s) | 2/912 (319.6 s); 1/991 (319.9 s); 47/933 (316.2 s) | 4/906 (319.6 s); 0/1006 (319.9 s); 43/946 (316.3 s) | 5/937 (319.6 s); 0/1061 (319.9 s); 46/978 (316.3 s) |

## p95 TTFT (ms) at each cutoff

| Workload | Policy | 0 s | 15 s | 20 s | 30 s | 45 s | 60 s |
|---|---|---|---|---|---|---|---|
| P2 @ 13 | round-robin | 5,756 | 5,733 | 5,633 | 5,243 | 5,117 | 4,964 |
| P2 @ 13 | least-request | 5,710 | 5,674 | 5,640 | 5,449 | 5,378 | 5,269 |
| P2 @ 13 | prefix-aware | 2,032 | 134 | 107 | 103 | 101 | 103 |
| P2 @ 13 | cost-aware | 1,924 | 105 | 101 | 99 | 98 | 98 |
| P3 @ 13 | round-robin | 682 | 372 | 361 | 343 | 362 | 344 |
| P3 @ 13 | least-request | 534 | 315 | 313 | 308 | 312 | 306 |
| P3 @ 13 | prefix-aware | 298 | 241 | 222 | 175 | 155 | 139 |
| P3 @ 13 | cost-aware | 284 | 225 | 185 | 169 | 138 | 107 |
| P2 @ 8 | round-robin | 692 | 362 | 362 | 362 | 368 | 374 |
| P2 @ 8 | least-request | 801 | 483 | 481 | 484 | 485 | 490 |
| P2 @ 8 | prefix-aware | 264 | 90 | 88 | 87 | 86 | 86 |
| P2 @ 8 | cost-aware | 262 | 89 | 88 | 87 | 86 | 86 |
| P1 @ 13 | round-robin | 450 | 85 | 85 | 85 | 85 | 85 |
| P1 @ 13 | least-request | 472 | 86 | 86 | 85 | 85 | 86 |
| P1 @ 13 | prefix-aware | 123 | 96 | 95 | 95 | 95 | 95 |
| P1 @ 13 | cost-aware | 108 | 95 | 95 | 94 | 95 | 95 |
| P4 @ 5 | round-robin | 4,931 | 4,962 | 4,965 | 4,987 | 5,033 | 5,069 |
| P4 @ 5 | least-request | 4,167 | 4,220 | 4,229 | 4,245 | 4,267 | 4,317 |
| P4 @ 5 | prefix-aware | 4,190 | 4,219 | 4,227 | 4,246 | 4,265 | 4,315 |
| P4 @ 5 | cost-aware | 4,379 | 4,398 | 4,406 | 4,432 | 4,448 | 4,472 |

## Policies paired by round

Rounds share prompts and arrival times, so each round compares like with like. Differences are the first policy minus the second. Range is the second policy's largest round minus its smallest.

| Workload | Policies | Metric | Round 1 | Round 2 | Round 3 | Better in | Mean gap | Range |
|---|---|---|---|---|---|---|---|---|
| P2 @ 13 | cost-aware vs prefix-aware | p95 TTFT, full run | -7.1% | -11.4% | +1.4% | 2/3 | -108.3 ms | 1,035.2 ms |
| P2 @ 13 | cost-aware vs prefix-aware | p95 TTFT, after 30 s | +0.5% | -3.7% | -7.1% | 2/3 | -3.6 ms | 6.2 ms |
| P2 @ 13 | cost-aware vs prefix-aware | goodput, full run | +0.14 | -0.01 | +0.09 | 2/3 | +0.08 req/s | 0.55 req/s |
| P2 @ 13 | cost-aware vs prefix-aware | cache hits, full run | +1.06 | +0.71 | +1.18 | 3/3 | +0.98 pp | 0.47 pp |
| P2 @ 13 | cost-aware vs least-request | p95 TTFT, full run | -60.0% | -74.4% | -65.5% | 3/3 | -3,786.6 ms | 730.3 ms |
| P2 @ 13 | cost-aware vs least-request | p95 TTFT, after 30 s | -98.0% | -98.1% | -98.4% | 3/3 | -5,350.0 ms | 882.2 ms |
| P2 @ 13 | cost-aware vs least-request | goodput, full run | +11.35 | +10.59 | +11.28 | 3/3 | +11.07 req/s | 1.14 req/s |
| P2 @ 13 | cost-aware vs least-request | cache hits, full run | +29.38 | +28.72 | +29.07 | 3/3 | +29.06 pp | 0.66 pp |
| P2 @ 13 | prefix-aware vs least-request | p95 TTFT, full run | -56.9% | -71.1% | -66.0% | 3/3 | -3,678.3 ms | 730.3 ms |
| P2 @ 13 | prefix-aware vs least-request | p95 TTFT, after 30 s | -98.0% | -98.0% | -98.3% | 3/3 | -5,346.4 ms | 882.2 ms |
| P2 @ 13 | prefix-aware vs least-request | goodput, full run | +11.21 | +10.60 | +11.19 | 3/3 | +11.00 req/s | 1.14 req/s |
| P2 @ 13 | prefix-aware vs least-request | cache hits, full run | +28.32 | +28.02 | +27.90 | 3/3 | +28.08 pp | 0.66 pp |
| P3 @ 13 | cost-aware vs prefix-aware | p95 TTFT, full run | -9.7% | -4.4% | +0.2% | 2/3 | -14.5 ms | 42.5 ms |
| P3 @ 13 | cost-aware vs prefix-aware | p95 TTFT, after 30 s | +1.5% | -6.4% | -3.1% | 2/3 | -5.7 ms | 149.6 ms |
| P3 @ 13 | cost-aware vs prefix-aware | goodput, full run | +0.03 | +0.05 | +0.02 | 3/3 | +0.03 req/s | 0.05 req/s |
| P3 @ 13 | cost-aware vs prefix-aware | cache hits, full run | +0.24 | +0.51 | +0.65 | 3/3 | +0.46 pp | 0.59 pp |
| P3 @ 13 | cost-aware vs least-request | p95 TTFT, full run | -43.0% | -41.2% | -54.3% | 3/3 | -250.3 ms | 165.9 ms |
| P3 @ 13 | cost-aware vs least-request | p95 TTFT, after 30 s | -64.8% | -50.1% | -21.5% | 3/3 | -139.0 ms | 31.1 ms |
| P3 @ 13 | cost-aware vs least-request | goodput, full run | +0.29 | +0.28 | +0.44 | 3/3 | +0.34 req/s | 0.22 req/s |
| P3 @ 13 | cost-aware vs least-request | cache hits, full run | +8.81 | +9.58 | +8.82 | 3/3 | +9.07 pp | 0.60 pp |
| P3 @ 13 | prefix-aware vs least-request | p95 TTFT, full run | -36.9% | -38.5% | -54.3% | 3/3 | -235.8 ms | 165.9 ms |
| P3 @ 13 | prefix-aware vs least-request | p95 TTFT, after 30 s | -65.3% | -46.7% | -19.0% | 3/3 | -133.3 ms | 31.1 ms |
| P3 @ 13 | prefix-aware vs least-request | goodput, full run | +0.26 | +0.24 | +0.42 | 3/3 | +0.30 req/s | 0.22 req/s |
| P3 @ 13 | prefix-aware vs least-request | cache hits, full run | +8.58 | +9.07 | +8.17 | 3/3 | +8.60 pp | 0.60 pp |
| P2 @ 8 | cost-aware vs prefix-aware | p95 TTFT, full run | -0.5% | – | – | 1/1 | -1.3 ms | – |
| P2 @ 8 | cost-aware vs prefix-aware | p95 TTFT, after 30 s | -0.4% | – | – | 1/1 | -0.4 ms | – |
| P2 @ 8 | cost-aware vs prefix-aware | goodput, full run | +0.01 | – | – | 1/1 | +0.01 req/s | – |
| P2 @ 8 | cost-aware vs prefix-aware | cache hits, full run | +0.18 | – | – | 1/1 | +0.18 pp | – |
| P2 @ 8 | cost-aware vs least-request | p95 TTFT, full run | -67.3% | – | – | 1/1 | -538.7 ms | – |
| P2 @ 8 | cost-aware vs least-request | p95 TTFT, after 30 s | -82.1% | – | – | 1/1 | -397.5 ms | – |
| P2 @ 8 | cost-aware vs least-request | goodput, full run | +0.35 | – | – | 1/1 | +0.35 req/s | – |
| P2 @ 8 | cost-aware vs least-request | cache hits, full run | +28.52 | – | – | 1/1 | +28.52 pp | – |
| P2 @ 8 | prefix-aware vs least-request | p95 TTFT, full run | -67.1% | – | – | 1/1 | -537.4 ms | – |
| P2 @ 8 | prefix-aware vs least-request | p95 TTFT, after 30 s | -82.0% | – | – | 1/1 | -397.2 ms | – |
| P2 @ 8 | prefix-aware vs least-request | goodput, full run | +0.34 | – | – | 1/1 | +0.34 req/s | – |
| P2 @ 8 | prefix-aware vs least-request | cache hits, full run | +28.34 | – | – | 1/1 | +28.34 pp | – |
| P1 @ 13 | cost-aware vs prefix-aware | p95 TTFT, full run | -0.7% | -25.7% | -1.8% | 3/3 | -14.5 ms | 53.9 ms |
| P1 @ 13 | cost-aware vs prefix-aware | p95 TTFT, after 30 s | -1.7% | -1.1% | +0.7% | 2/3 | -0.7 ms | 2.8 ms |
| P1 @ 13 | cost-aware vs prefix-aware | goodput, full run | +0.01 | +0.01 | +0.01 | 3/3 | +0.01 req/s | 0.01 req/s |
| P1 @ 13 | cost-aware vs prefix-aware | cache hits, full run | +0.29 | +0.35 | +0.41 | 3/3 | +0.35 pp | 0.12 pp |
| P1 @ 13 | cost-aware vs least-request | p95 TTFT, full run | -80.8% | -80.3% | -62.8% | 3/3 | -363.5 ms | 320.8 ms |
| P1 @ 13 | cost-aware vs least-request | p95 TTFT, after 30 s | +9.4% | +11.9% | +9.5% | 0/3 | +8.8 ms | 2.1 ms |
| P1 @ 13 | cost-aware vs least-request | goodput, full run | +0.39 | +0.49 | +0.26 | 3/3 | +0.38 req/s | 0.24 req/s |
| P1 @ 13 | cost-aware vs least-request | cache hits, full run | +1.18 | +1.12 | +1.18 | 3/3 | +1.16 pp | 0.00 pp |
| P1 @ 13 | prefix-aware vs least-request | p95 TTFT, full run | -80.7% | -73.4% | -62.1% | 3/3 | -349.0 ms | 320.8 ms |
| P1 @ 13 | prefix-aware vs least-request | p95 TTFT, after 30 s | +11.3% | +13.1% | +8.8% | 0/3 | +9.5 ms | 2.1 ms |
| P1 @ 13 | prefix-aware vs least-request | goodput, full run | +0.38 | +0.48 | +0.25 | 3/3 | +0.37 req/s | 0.24 req/s |
| P1 @ 13 | prefix-aware vs least-request | cache hits, full run | +0.88 | +0.76 | +0.76 | 3/3 | +0.80 pp | 0.00 pp |
| P4 @ 5 | cost-aware vs prefix-aware | p95 TTFT, full run | +3.9% | +6.3% | +2.6% | 0/3 | +189.0 ms | 1,598.9 ms |
| P4 @ 5 | cost-aware vs prefix-aware | p95 TTFT, after 30 s | +4.0% | +5.6% | +3.0% | 0/3 | +185.4 ms | 1,617.4 ms |
| P4 @ 5 | cost-aware vs prefix-aware | goodput, full run | -0.10 | -0.17 | -0.10 | 0/3 | -0.12 req/s | 0.33 req/s |
| P4 @ 5 | cost-aware vs prefix-aware | cache hits, full run | +0.00 | +0.00 | +0.03 | 1/3 | +0.01 pp | 0.09 pp |
| P4 @ 5 | cost-aware vs least-request | p95 TTFT, full run | +5.3% | +6.0% | +3.4% | 0/3 | +211.4 ms | 1,642.0 ms |
| P4 @ 5 | cost-aware vs least-request | p95 TTFT, after 30 s | +4.2% | +4.9% | +3.9% | 0/3 | +186.6 ms | 1,678.8 ms |
| P4 @ 5 | cost-aware vs least-request | goodput, full run | -0.08 | -0.21 | -0.14 | 0/3 | -0.14 req/s | 0.27 req/s |
| P4 @ 5 | cost-aware vs least-request | cache hits, full run | +0.00 | +0.06 | +0.11 | 2/3 | +0.06 pp | 0.00 pp |
| P4 @ 5 | prefix-aware vs least-request | p95 TTFT, full run | +1.3% | -0.3% | +0.8% | 1/3 | +22.5 ms | 1,642.0 ms |
| P4 @ 5 | prefix-aware vs least-request | p95 TTFT, after 30 s | +0.1% | -0.6% | +0.9% | 1/3 | +1.3 ms | 1,678.8 ms |
| P4 @ 5 | prefix-aware vs least-request | goodput, full run | +0.02 | -0.04 | -0.04 | 1/3 | -0.02 req/s | 0.27 req/s |
| P4 @ 5 | prefix-aware vs least-request | cache hits, full run | +0.00 | +0.06 | +0.09 | 2/3 | +0.05 pp | 0.00 pp |

## Requests diverted from their cached replica for load

Requests per cell, from the route snapshots taken before and after it.

| Workload | Policy | Diverted, each round | Mean | No cached prefix, each round | Mean latency after 30 s (s) | Mean in flight after 30 s, both replicas |
|---|---|---|---|---|---|---|
| P2 @ 13 | prefix-aware | 18, 12, 20 | 16.7 | 80, 80, 80 | 1.17 | 15.0 |
| P2 @ 13 | cost-aware | 0, 0, 0 | 0.0 | 80, 80, 80 | 1.17 | 15.0 |
| P3 @ 13 | prefix-aware | 4, 5, 3 | 4.0 | 85, 86, 95 | 1.20 | 15.5 |
| P3 @ 13 | cost-aware | 1, 0, 0 | 0.3 | 83, 82, 87 | 1.19 | 15.4 |
| P2 @ 8 | prefix-aware | 3 | 3.0 | 80 | 1.12 | 8.9 |
| P2 @ 8 | cost-aware | 0 | 0.0 | 80 | 1.13 | 9.0 |
| P1 @ 13 | prefix-aware | 5, 7, 7 | 6.3 | 20, 20, 20 | 1.16 | 14.9 |
| P1 @ 13 | cost-aware | 0, 1, 0 | 0.3 | 20, 20, 20 | 1.15 | 14.8 |
| P4 @ 5 | prefix-aware | 0, 0, 0 | 0.0 | 1600, 1599, 1598 | 7.85 | 38.4 |
| P4 @ 5 | cost-aware | 0, 0, 0 | 0.0 | 1600, 1599, 1598 | 8.00 | 39.1 |

On the P1–P3 request shape a cached prefix saves 0.07256 × 3072 = 222.9 ms-equivalent. Each queued cache hit adds 0.1 × (0.07256 × 192 + 1.27 × 64) = 9.5. Cost-aware therefore leaves a cached replica only when it holds about 23 more requests than the other one.

## P4 by output length

p95 TTFT (ms) of the requests in each band, mean of rounds.

| Policy | 64–191 tokens | 192–319 tokens | 320–448 tokens |
|---|---|---|---|
| round-robin | 4,842 | 5,002 | 4,880 |
| least-request | 4,171 | 4,124 | 4,188 |
| prefix-aware | 4,158 | 4,176 | 4,186 |
| cost-aware | 4,345 | 4,403 | 4,409 |

## P4 median TTFT (ms) by 30 s window of send time

| Round | Policy | 0 s | 30 s | 60 s | 90 s | 120 s | 150 s | 180 s | 210 s | 240 s | 270 s | 300 s | Cost-aware higher in |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | least-request | 230 | 540 | 2,956 | 304 | 1,318 | 1,919 | 4,163 | 3,034 | 608 | 1,079 | 312 |  |
| 1 | cost-aware | 231 | 622 | 3,094 | 382 | 1,587 | 2,196 | 4,536 | 3,404 | 832 | 1,002 | 322 | 10/11 |
| 2 | least-request | 191 | 1,487 | 1,261 | 477 | 1,785 | 4,393 | 3,328 | 2,018 | 375 | 564 | 3,942 |  |
| 2 | cost-aware | 207 | 1,542 | 1,436 | 732 | 1,852 | 4,739 | 3,806 | 2,597 | 439 | 502 | 3,888 | 9/11 |
| 3 | least-request | 347 | 2,104 | 2,807 | 1,269 | 803 | 344 | 1,135 | 2,383 | 1,413 | 283 | 741 |  |
| 3 | cost-aware | 410 | 2,220 | 3,044 | 1,489 | 874 | 514 | 1,282 | 2,599 | 1,750 | 504 | 929 | 11/11 |
