# Report 05 — Admission control and replica failure

**PASS — 14/14 audited matrix runs, both real-vLLM failure drills.**
25,800 matrix requests: 23,923 completed, 1,877 intentional HTTP 429 rejections,
zero other failures. Measured on Duke CS GPUs on Dec 29, 2026 (ET).
The dashboard work is not part of this result.

## Question and fixed design

Can the gateway shed overload without sacrificing useful throughput, and can
it exclude a dead replica without creating new 502 errors? This is the physical
GPU follow-up to the [preregistered design and simulations](05-preregistered-predictions.md).
The predictions remain unchanged. See [plan](../plans/week5-admission-control.md),
[admission decision](../decisions/0009-admission-control.md) and
[Week 4](04-cost-routing.md).

- Exact measured checkout: `5c53c2baea1e27cec69f3d46e476ec4b31394105` (clean; both GPU manifests match).
- Two NVIDIA RTX PRO 6000 Blackwell Max-Q GPUs, one vLLM replica each, Qwen3-8B
  (revision `b968826d9c46dd6066d109eabc6255188de91218`), vLLM 0.34.0,
  PyTorch 2.14.0+cu130, Python 3.12.16, bf16, 4,096 maximum model length,
  16 sequences, 192,000 KV-cache tokens per replica, Triton attention, eager mode,
  GPU memory utilization 0.45 and prefix caching enabled.
- Frozen cost-aware router: α=0.1, βp=0.07256 and βd=1.27 ms/token.
  One retry in both arms, limit off or 18 in-flight requests per replica.
- Open-loop Poisson arrivals, same workload generation seed within each pair,
  alternating which arm runs first, prefix caches reset before every run.
  P2: shared 3,072-token prefix + 192-token suffix, 64 output tokens.
  P4: mixed random lengths (2,048/256, range ratio 0.75).
- P2 @ 24 req/s: 2,880 requests/run, 120 s, three paired rounds.
  P4 @ 6 req/s: 900 requests/run, 150 s, three pairs.
  P2 @ 13 req/s: 1,560 requests/run, 120 s, one pair.

The **primary goodput** is the fraction of **all requests sent at least 30 s
after the first send** that meet both TTFT ≤ 1,000 ms and TPOT ≤ 40 ms,
multiplied by offered requests/s. Rejections count as misses; draining a
backlog does not penalize this measure twice. Full-run goodput instead uses
the benchmark's elapsed time. TTFT percentiles are for successfully answered
requests; TPOT in the tables is the full-run percentile. Aggregates are
arithmetic means across rounds (not pooled percentiles); rejection percentages
are the fraction of all sent requests, including the first 30 s.

## Execution and rerun provenance

The first attempt is excluded: the first drill killed the worker before the
client entered its measured request loop, and the second workload failed at
the vLLM benchmark client's pandas import, so the dependent matrix never ran.
These were test-harness/environment failures, not evidence that routing failed.
The timing fix waits for the unbuffered benchmark-start marker before starting
the kill delay, with an explicit startup timeout and client-exit check
([fix commit](https://github.com/yuancx2025/AdaptiveServe/commit/ca538cf890c2a261f326bf21be3745dfcf3534bf)).
The missing pandas 2.2.3 dependency was installed in the existing vLLM Conda
environment; the engine, Torch and transformers versions stayed pinned.
Workloads, delays, limit, routing, SLOs and model settings were unchanged.

| Stage | Result | Evidence |
|---|---|---|
| CPU preflight rerun | PASS | Pinned checkout, environment/import check; 550 tests passed in 109.03 s |
| GPU-7 | PASS | Functional gate, both failure drills and recovery; [manifest](../../experiments/raw/week5-gpu7/manifest.json) |
| GPU-8 | COMPLETED | 14/14 valid matrix runs; 51 min 45 s elapsed; [manifest](../../experiments/raw/week5-gpu8/manifest.json) |

The final matrix finished at 22:43:18 ET on Dec 29. The rerun used fresh
allocations with GPU-8 gated on successful GPU-7; no original partial
measurements were mixed into the result.

## GPU-7 — Reliability

The direct engine and gateway checks passed, including round-robin cycling,
least-request steering under load, and worker recovery
([routing checks](../../experiments/raw/week5-gpu7/routing-check.csv)).
The [admission check](../../experiments/raw/week5-gpu7/limit-check.json)
launched 40 requests with a limit of 18: 36 accepted, four rejected, peak
in-flight and peak vLLM running+waiting were 18 on **each** replica.
[Both engines reported 192,000 KV-cache tokens](../../experiments/raw/week5-gpu7/kv-capacity.csv).

| Drill | Sent | OK | Cut streams | 429 | 502 | Kill after run-start marker | Down after kill | Full-run p95 TTFT / TPOT |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Least-request, 4 req/s, no limit | 200 | 196 | 4 | 0 | 0 | 20.011 s | 0.031 s | 89 / 17.6 ms |
| P2, 13 req/s, limit 18 | 1,560 | 1,067 | 5 | 488 | 0 | 50.011 s | 0.116 s | 818 / 44.2 ms |

Both failures were detected with reason `refused`; one request in each drill
was answered by the second worker. The first drill's replacement became
healthy 40.119 s after it was started, and subsequent requests reached both
replicas. Four/five already-started streams were cut, not silently replayed.
This matches the no-fresh-502 prediction, with four cuts instead of about
three in the light drill. In Week 2 the same light drill, with the same seed, had
12 responses with `502` and 3 cut streams, and replica-b was taken out after 3.3 s
([Report 02](02-distributed.md#replica-kill-and-restart)). Failed requests went
from 15 to 4 of 200. It is evidence of graceful failure, **not** zero
request loss.

The loaded drill rejected 31.28% over the entire run. The preregistration
expected roughly one quarter of later requests to be rejected; the actual
later rejection fraction was considerably higher. As a post-hoc check of
survivor behavior, from 60 s after the first client send (roughly 10 s after
the kill marker), 399/787 requests completed and 388/787 were rejected
(49.30%); there were no other failures. Among those 399 accepted requests,
394 had TTFT ≤ 1 s, with p95 TTFT 773 ms, p95 TPOT 43.9 ms, and 336 met both
SLOs. This suggests the survivor's effective capacity was lower than the
rough preregistered estimate. The 60 s window is illustrative, not an
extra preregistered gate and not a direct measurement of when its cache
finished warming. From 50 s after the first client send, the rejection share
was likewise 49.89% (455/912).

### Why the survivor rejected half (post-hoc)

The prediction was wrong, not the gateway. It assumed that one replica serves half
of what two do, about 10 requests/s. That holds only while each replica needs to
remember half of the prefixes. After the kill the survivor gets all 80. They are
80 × 3,072 = 245,760 tokens, and its cache holds 192,000, so at most 62 prefixes
fit at a time. Requests keep evicting each other's prefixes, and each miss costs
about 220 ms of GPU time.

Simulating one replica with the drill's traffic and limit gives the measured
numbers. Requests after the warm-up (cache hits: whole run), mean of four seeds:

| Case | Cache hits | Rejected | Answered/s |
|---|---:|---:|---:|
| **Measured:** the survivor, from 10 s after the kill | not recorded | **49.3%** | **6.65** |
| SIMULATED: one replica, all 80 prefixes | 61.9% | 49.4% | 6.58 |
| SIMULATED: the same with twice the cache | 87.6% | 16.3% | 10.88 |
| SIMULATED: one replica, only its own 40 prefixes | 91.1% | 14.6% | 11.10 |

Week 3 measured the same limit in another way. Under least-request both replicas saw
all 80 prefixes, and together served 12.74 requests/s, or 6.37 each
([Report 03](03-prefix-routing.md#gpu-3-matrix)).

**What it means.** Losing one of two replicas cost about two thirds of the capacity
for this workload, because half of the cache went with it. Cache-aware routing lets
the fleet use its caches as one large one. That is where its gain comes from, and it
is also what a failure takes away. To survive the loss of a replica, the remaining
caches have to hold the working set, not only the remaining GPUs the load.

This is a diagnosis, not a measurement: the survivor's hit rate during the drill is
not in the committed evidence. The gateway's snapshots before and after the drill
have vLLM's cache counters, so the full evidence can test it.
[Simulated cases](week5/survivor-simulated.csv).

[Raw drill summaries](../../experiments/raw/week5-gpu7/) ·
[Event timestamps](../../experiments/raw/week5-gpu7/events.csv) ·
[Drill client results and post-hoc counts](week5/drills.json).

## GPU-8 — Performance: simulated predictions vs. measurements

The "pred." columns are **simulated**; all other result columns below are
actual GPU measurements. Goodput and throughput are in requests/s. The
reported post-warm-up goodput here is computed from the detailed client
arrays' exact numerator/denominator, rather than the rounded
`slo_share_after` exported by the summarizer.

| Workload | Limit | Rounds | Pred. goodput after 30 s | Measured goodput after 30 s | Measured full-run goodput | Completed throughput | Rejected %, pred./meas. | p95 TTFT after 30 s ms, pred./meas. | Full-run p95 TPOT ms | Measured cache hit % |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| P2 @ 24 | off | 3 | 0.00 | **0.00** | 0.00 | 21.57 | 0.0 / 0.00 | 9511 / 13310 | 27.2 | 91.12 |
| P2 @ 24 | 18 | 3 | 21.34 | **21.62** | 19.46 | 20.09 | 16.7 / 15.46 | 244 / 240 | 25.6 | 90.72 |
| P4 @ 6 | off | 3 | 0.00 | **0.04** | 0.44 | 4.82 | 0.0 / 0.00 | 36479 / 28372 | 27.3 | 0.00 |
| P4 @ 6 | 18 | 3 | 4.08 | **4.30** | 4.21 | 4.65 | 21.3 / 18.78 | 1278 / 1198 | 27.2 | 0.00 |
| P2 @ 13 | off | 1 | 13.00 | **13.00** | 11.55 | 12.88 | 0.0 / 0.00 | 63 / 99 | 34.1 | 89.29 |
| P2 @ 13 | 18 | 1 | 12.99 | **13.00** | 12.15 | 12.60 | 2.5 / 2.18 | 64 / 102 | 28.2 | 89.06 |

![Share of requests answered in time, late, or rejected, with and without the limit](week5/requests.svg)

The figure covers the whole run, cold start included, so its shares are lower than the
primary result. [Values](week5/requests.csv).

[Full original summary CSV](../../experiments/raw/week5-gpu8/summary.csv) ·
[Aggregate CSV](week5/aggregate.csv) · [Validation details](week5/validation.json).

### All individual rounds

| Load (req/s) | Round | Limit | Completed/sent | 429 | Good/sent after 30 s | Goodput after 30 s | Full-run goodput | p95 TTFT after 30 s ms | Full-run p95 TPOT ms | Peak sampled in-flight (one replica) | Max cache gap pp | Peak CPU % |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| P2 @ 24 | 1 | off | 2880/2880 | 0 | 0/2137 | 0.00 | 0.01 | 13646 | 27.5 | 180 | 0.55 | 39.0 |
| P2 @ 24 | 1 | 18 | 2406/2880 | 474 | 1916/2137 | 21.52 | 19.04 | 231 | 25.7 | 18 | 0.62 | 35.0 |
| P2 @ 24 | 2 | off | 2880/2880 | 0 | 0/2145 | 0.00 | 0.00 | 13000 | 27.1 | 177 | 0.49 | 40.0 |
| P2 @ 24 | 2 | 18 | 2464/2880 | 416 | 1954/2145 | 21.86 | 19.79 | 232 | 25.3 | 18 | 0.60 | 37.0 |
| P2 @ 24 | 3 | off | 2880/2880 | 0 | 0/2158 | 0.00 | 0.00 | 13284 | 27.0 | 178 | 0.58 | 41.0 |
| P2 @ 24 | 3 | 18 | 2434/2880 | 446 | 1932/2158 | 21.49 | 19.55 | 257 | 25.7 | 18 | 0.58 | 35.0 |
| P4 @ 6 | 1 | off | 900/900 | 0 | 3/735 | 0.02 | 0.29 | 26098 | 27.1 | 89 | 0.00 | 26.0 |
| P4 @ 6 | 1 | 18 | 733/900 | 167 | 526/735 | 4.29 | 4.25 | 1169 | 26.8 | 18 | 0.00 | 25.0 |
| P4 @ 6 | 2 | off | 900/900 | 0 | 11/744 | 0.09 | 0.78 | 31153 | 27.7 | 96 | 0.00 | 29.0 |
| P4 @ 6 | 2 | 18 | 725/900 | 175 | 506/744 | 4.08 | 4.13 | 1262 | 28.3 | 18 | 0.00 | 31.0 |
| P4 @ 6 | 3 | off | 900/900 | 0 | 0/711 | 0.00 | 0.24 | 27864 | 27.0 | 92 | 0.00 | 28.0 |
| P4 @ 6 | 3 | 18 | 735/900 | 165 | 537/711 | 4.53 | 4.26 | 1164 | 26.6 | 18 | 0.00 | 25.0 |
| P2 @ 13 | 1 | off | 1560/1560 | 0 | 1162/1162 | 13.00 | 11.55 | 99 | 34.1 | 35 | 0.54 | 29.0 |
| P2 @ 13 | 1 | 18 | 1526/1560 | 34 | 1162/1162 | 13.00 | 12.15 | 102 | 28.2 | 18 | 0.53 | 25.0 |

## Validity audit

**14/14 valid.** The job's summarizer completed and reported 14 runs, and the
following were additionally inspected in the original artifacts:

| Preregistered condition | Measured evidence |
|---|---|
| Expected requests | 25,800/25,800 accounted for; 23,923 OK and 1,877 429; no other failures |
| Client/gateway rejection agreement | Exact in all 14 before/after pairs |
| Per-replica limit | All seven limited cells peaked at 18; no one-second sample exceeded it. Unlimited peak 180 |
| Worker health | Both up throughout all matrix cells; before/after transition counters unchanged |
| Reservation ledger | Zero in-flight, prefill and decode reservations in all 28 before/after snapshots |
| Cache resets | Both vLLM logs show 15 successful prefix-cache resets each (bring-up + 14 cells) |
| Predicted vs. counted cache hits | Max gap 0.62 percentage points, below 5-point threshold |
| Gateway CPU | Peak 41% of one core, below 70% |
| Paired arrivals | All seven pairs' counts and input lengths matched; maximum 8 ms difference in relative send offsets rounded to milliseconds. Workloads reused within pairs by the benchmark script; prompt text itself was not independently hash-compared |

**Not committed yet:** the per-request client results, the route samples and snapshots,
and the per-request tables of the drills. Weeks 2 to 4 committed theirs. Until then the
primary result can be checked for consistency, but not recomputed from the repository.

The audit is compact; the private per-request client JSONs, before/after
snapshots, route samples and server logs were inspected on the cluster and
are not committed wholesale. Per-run counts, cache shares, CPU, throughput,
latencies and route peaks are preserved in the summary; the compact audit
records checks and exact post-warm-up counts. Manifests omit Slurm job IDs
and the evidence excludes hostnames, paths, user identifiers, prompt/output
text and server logs, following the repository's sanitization convention.

## Conclusions and limitations

1. **P2 overload:** limiting each replica to 18 delivers 21.62 req/s
   of post-warm-up SLO goodput instead of zero, consistently across three
   rounds. The measured p95 accepted TTFT falls from 13.31 s to 240 ms
   (about 55× lower). Completed throughput drops from 21.57 to 20.09
   req/s (about 6.8%), and 15.46% of requests are rejected: sacrificing
   admitted volume improves useful work, rather than hiding rejects from
   the denominator. The primary measured value is close to, but slightly
   above, the simulated 21.34 req/s.
2. **P4 overload:** the same direction holds in all three rounds (0.04 to
   4.30 req/s primary goodput). Measured unlimited p95 after warm-up
   was 28.37 s, less pessimistic than the simulated 36.48 s. The
   limited p95 is still 1.20 s, above the TTFT SLO; admission at 18 is
   not sufficient to meet every P4 objective. Full-run TPOT p95 is
   about 27 ms in both arms. The next experiment could compare 16 vs. 18
   under the same workload; no such run has been done.
3. **P2 moderate:** both arms meet both SLOs on all 1,162 requests sent
   after 30 s (13 req/s primary goodput). Limit 18 rejects 34 requests
   in the full run (2.18%) and increases full-run goodput from 11.55 to
   12.15 req/s; this is one pair, not a replicated estimate.
4. **Locality:** the mean counted cache hit share changes by −0.40
   percentage points for P2 @ 24 and −0.23 points for P2 @ 13, with
   zero hits in P4. The measured drop is under one point for both P2
   conditions. The predicted-vs-counted gap stays under the validity
   threshold.
5. **Reliability:** no new 502 responses in either real kill drill;
   already-started streams can still be truncated. The survivor rejected
   twice what was predicted, because the prediction ignored that half of the
   cache is lost with the replica ([diagnosis](#why-the-survivor-rejected-half-post-hoc)).

### How far this goes

- **"0 to 21.62" is not a speedup.** Under any overload that lasts, the arm without a
  limit ends near 0, because the queue only grows. The result is that about 90% of the
  requests sent after the warm-up are answered in time although more arrive than fit.
- **The overload was mild.** 24 requests/s is 1.1 times what the replicas completed
  without a limit (21.57), and 1.2 times Week 3's closed-loop capacity (20.01).
- **The spill rule was hardly tested.** It moved 17 of the 11,023 requests answered with
  the limit on. It is
  a safety valve for traffic that shares one prefix, which this matrix does not have.
- **The gateway's limit was not compared with vLLM's own** (`--max-num-queued-reqs`), so
  this does not show that a limit in the gateway is better than one in the engine.
- **The client never retries a `429`.** Real clients do, and then the offered load rises.

These results support the preregistered directional hypotheses on this
hardware and these workloads. Three pairs per overload condition and one
moderate pair do not support broad statistical significance, universal
optimality of 18, or generalized speedup claims. The gateway's dashboard
work and the follow-up limit-16 experiment remain separate tasks.

## Reproduce

On the cluster, from a clean checkout of the measured commit:

```bash
source deploy/slurm/site.env
DRILLS_ONLY=1 GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week5-admission.sbatch w5-drills
GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week5-admission.sbatch w5-main
```

The figure, its values and the simulated cases of the survivor, from the committed files:

```bash
uv run python -m benchmarks.week5_report
```
