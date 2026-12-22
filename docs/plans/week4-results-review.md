# Week 4 results review: what holds, what doesn't, and how to fix it

Written December 21, 2026, after the GPU-5 runs (PR #17, measured at commit
`527f7dd`). It reviews [Report 04](../reports/04-cost-routing.md) against the
raw evidence and plans the corrections. Nothing here re-runs or retunes the
preregistered experiment.

**Verdict.** The benchmark was run well and the v0.4 gate passes. The data is
sound. Three of the report's conclusions need correcting, one negative result
is understated, and the experiment did not exercise the part of cost-aware
routing it was meant to test. All of it can be fixed in the write-up without
GPU time. Two optional GPU follow-ups would confirm the post-hoc findings.

## How this review was done

The 52 cells' per-request arrays (`ttfts`, `latencies`, `start_times`,
`input_lens`, `output_lens`) and route snapshots were re-analysed with a
separate, ad hoc script that shares no code with `benchmarks/week4_report.py`.
Everything marked **post-hoc** below was not in the preregistration. It
explains the preregistered results; it does not replace them.

## What is right

| Check | Evidence | Status |
| --- | --- | --- |
| Predictions before the runs | Preregistration committed 15:11 UTC Dec 20; first main run started 15:17 UTC. All three jobs ran `527f7dd`, clean | ✅ |
| The numbers are what the files say | Recomputed p95 TTFT and goodput match `summary.csv` exactly in all 52 cells (max difference 0.0000) | ✅ |
| Policies saw the same traffic | Within each round, identical input and output lengths for every policy; send times within 2.2 ms of each other | ✅ |
| Complete matrix | 52/52 cells, 83,200/83,200 requests, 0 failures. The timed-out controls job was excluded, disclosed, and retried with the same frozen settings | ✅ |
| Week 3 regression checks | Cache estimate within 0.67 pp of vLLM on every replica; gateway CPU at most 30% of a core | ✅ |
| Work ledger | Zero reserved work before and after every cell (validator) | ✅ |
| Honest reporting | Individual rounds shown; means of round statistics, not pooled percentiles; P4's negative result reported | ✅ |
| A predicted overload happened | Round robin and least-request (about 60% cache hits, capacity about 12.7 req/s) stay overloaded at 13 req/s on P2 after warm-up: p95 TTFT 5.2–5.4 s | ✅ |

**The gate stands.** All four conditions are met. Nothing below changes that.

## What is wrong or overstated

### W1. The full-run p95 mostly measures the cold start (methodology, high impact on interpretation)

Each cell starts with empty caches (by design, Week 3 rule), and a cell is
only 123 s long at 13 req/s. The first request for each prefix is a miss that
costs a full 3,072-token prefill (about 220 ms of GPU time). On P2, 80 prefixes
are first seen mostly in the first 20 s, so both replicas queue up for a while.
That transient sets the p95 of the whole run.

**Post-hoc:** p95 TTFT for requests sent after the first 30 s, mean of rounds:

| Workload | Round robin | Least-request | Prefix-aware | Cost-aware |
| --- | ---: | ---: | ---: | ---: |
| P2 @ 13, full run | 5,756 | 5,710 | 2,032 | 1,924 |
| P2 @ 13, after 30 s | 5,243 | 5,449 | **103** | **99** |
| P3 @ 13, full run | 682 | 534 | 298 | 284 |
| P3 @ 13, after 30 s | 343 | 308 | 175 | 169 |
| P1 @ 13, full run | 450 | 472 | 123 | 108 |
| P1 @ 13, after 30 s | **85** | **85** | 95 | 94 |
| P2 @ 8, full run | 692 | 801 | 264 | 262 |
| P2 @ 8, after 30 s | 362 | 484 | 87 | 87 |

On P2 @ 13, every prefix-aware and cost-aware request slower than 1 s was sent
in the first 30 s, in all three rounds. The result does not depend on the
cutoff: from 15 s to 60 s, P1 stays at 85–86 ms for least-request and 95–96 ms
for prefix-aware, and P2 at 98–134 ms for the two cache policies. P3 is still
settling at 60 s (139 and 107 ms), because Zipf's rare prefixes keep arriving
for the first time throughout the run.

**Why it matters.** "Cost-aware cuts P2's p95 by 5%" is a statement about how
the policies behave while the caches fill. In steady state, which is what a
long-running gateway mostly sees, both cache policies sit near 100 ms.

### W2. "A modest improvement over prefix-aware" is stronger than three rounds allow (statistics)

Paired by round (same prompts, same arrival schedule):

| Comparison | Round 1 | Round 2 | Round 3 | Better in |
| --- | ---: | ---: | ---: | ---: |
| P2 @ 13 p95, cost-aware vs prefix-aware | −7.1% | −11.4% | +1.4% | 2/3 |
| P3 @ 13 p95, cost-aware vs prefix-aware | −9.7% | −4.4% | +0.2% | 2/3 |
| P2 @ 13 goodput difference (req/s) | +0.14 | −0.01 | +0.09 | 2/3 |
| P2 @ 13 p95 after 30 s (post-hoc) | +0.5% | −3.7% | −7.1% | 2/3 |
| P3 @ 13 p95 after 30 s (post-hoc) | +1.5% | −6.4% | −3.1% | 2/3 |

The spread between rounds is far larger than the gap between policies.
Prefix-aware's P2 p95 was 2,550, 1,515 and 2,031 ms across the three rounds, a
1,035 ms range, against a policy gap of about 100–180 ms. Winning at least
2 of 3 paired rounds happens half the time by chance alone. The one consistent
difference is cache hits: cost-aware is about 1 pp higher in every round on
P2 (89.4% against 88.2–88.7%) and on P3.

**Correct reading:** cost-aware is indistinguishable from prefix-aware on tail
latency and goodput at this sample size, with a small, consistent gain in
cache hits.

### W3. Cost-aware never weighed load, so the cost model went untested (missing mechanism)

Route snapshots, requests diverted for load per cell (mean of rounds):

| Workload | Prefix-aware (gap 8) | Cost-aware (α = 0.1) |
| --- | ---: | ---: |
| P1 @ 13 | 6.3 | 0.3 |
| P2 @ 8 | 3.0 | 0.0 |
| P2 @ 13 | 16.7 | 0.0 |
| P3 @ 13 | 4.0 | 0.3 |

At α = 0.1 on the P1–P3 request shape, cost-aware would leave a cached replica
only at a gap of about 23 requests: each queued hit costs 0.1 × 95.3 = 9.5
ms-equivalent, against 223 saved. In steady state the system held about 15
requests in flight in total (Little's law: 13 req/s × 1.17 s mean latency), so
that gap never happens. Cost-aware therefore ran as "always follow the cache",
and its only behavioural difference from prefix-aware was skipping the 3–17
diversions that prefix-aware makes. Those are the ~1 pp of hits in W2.

**What the experiment did test:** "never leave the cache" against "leave at a
gap of 8" on uniform-length workloads. The answer is that never leaving is at
least as good. **What it did not test:** whether weighing estimated work
helps, because the weighing never changed a decision on P1–P3.

### W4. The P1 conclusion is backwards in steady state (wrong conclusion)

The report says P1 under open-loop arrivals "did not reproduce Week 3's
closed-loop least-request advantage", based on cost-aware's −77% p95 against
least-request. That gap is entirely the cold start. Least-request and round
robin compute each of the 20 prefixes on both replicas, so they pay twice as
many cold prefills. Every one of their requests slower than 300 ms was sent in
the first 20 s (90 of 90, 98 of 98 and 76 of 76 for least-request).

After the warm-up, least-request and round robin have a p95 of 85 ms, against
95 ms for prefix-aware and cost-aware (+12%), at every cutoff from 15 to 60 s.
**Post-hoc, Week 3's direction does reproduce in steady state, with a smaller
gap.** Cost-aware vs prefix-aware after 30 s is −1.7%, −1.1% and +0.7%, a tie.

### W5. P4's negative result is understated (consistency not reported)

The report says work balancing "did not improve" P4. It is more specific than
that: cost-aware is **worse than least-request in all three rounds**.

- p95 TTFT +5.3%, +6.0%, +3.4%; goodput −0.08, −0.21, −0.14 req/s.
- Worse in every output-length band (p95: 4,345/4,403/4,409 ms against
  4,171/4,124/4,188 for 64–191, 192–319 and 320–448 output tokens).
- Higher median TTFT in 10 of 11 thirty-second windows of round 1.

P4 at 5 req/s is a bursty, near-capacity regime. The median TTFT per window
swings from 230 to 4,500 ms, in the same windows for every policy, because the
arrival schedule and lengths are shared. So the p95 is set by a few burst
episodes, and the comparison is about how fast each policy drains the same
bursts.

**Hypothesis (unproven):** the ledger overstates the load of requests that are
mostly done. It keeps each request's full prefill reserved after prefill has
finished, and its full `max_tokens` until the last token. On P4 that misjudges
which replica is less busy more often than least-request's plain count does.
ADR 0007 already lists this as a known overstatement.

### W6. Smaller issues

- **Simulator on decode-heavy load.** P4's simulated p95 was 16.9 s against
  4.2 s measured, and goodput 0.30 against 1.99 req/s. Its 16-slot batch model
  is too pessimistic for long outputs. P3's predicted tail gain (−19.6%) was
  measured at −4.9%. P2's −5.3% matched exactly, which given W2's noise is
  luck. Cache-hit predictions were within about 1 pp everywhere.
- **PRE-1 answer not recorded.** The plan ticks "whether `CustomDataset` reads
  an output length per row" but doesn't say what the answer was. P5 depends
  on it.
- **The report generator has no tests.** `benchmarks/week4_report.py`
  (485 lines) produces every number in Report 04 and has no unit tests.
- **The pilot already used α = 0.1** before the preregistration formally chose
  it. The choice came from the simulator sweep on P2/P3, so it is not
  circular, but the report should say so.

## How to fix it

Ordered; each step is small and reviewable. F1–F4 need no GPU.

| ID | What | Needs | Done when |
| --- | --- | --- | --- |
| F1 | Post-hoc analyses in `week4_report.py`: `--warmup-seconds` (steady-state p95, goodput and cold share of slow requests), a cutoff robustness table (0/15/20/30/45/60 s), paired per-round differences, and load-diversion counts from route snapshots. Unit tests for these and for the existing p95/goodput code on fixture JSONs | local | Tests pass; it reproduces this review's tables from the committed evidence |
| F2 | Rewrite Report 04's conclusions. Keep the preregistered full-run results as the primary result, and the gate as PASS. Add a "Post-hoc analyses" section (W1, W3, W4) labelled as such. Reword P2/P3 per W2, fix the P1 bullet per W4, state P4 per W5, add the α = 0.1 pilot note | F1 | Every claim traces to a table F1 generates |
| F3 | ADR 0007 consequences: at α = 0.1 on uniform-length cache workloads the policy never diverts; P4 is a measured case of the ledger's overstatement hurting | – | Short addition, no decision changed |
| F4 | Record PRE-1's per-row output length answer in the plan, so the P5 decision is visible | your notes from PRE-1 | One line in the plan |
| F5 | Simulator: calibrate the batch-slot limit for decode-heavy load from P4's measured data, and add P4 as a `validate` case | local | `validate` shows P4 within the Week 3 tolerance, or the gap is documented |
| F6 | Test the W5 hypothesis in the simulator first: release prefill at the first token, and decay reserved decode as tokens stream. Only if it moves P4, plan a GPU check | F5 | A SIMULATED table: P4 with each release variant |
| F7 (optional GPU, about 1 h) | Preregister and run a **steady-state window**: per cell, send warm-up requests that are not measured, then measure 1,600. P1 and P2 at 13 req/s, prefix-aware vs least-request vs cost-aware, 3 rounds. Confirms W1 and W4 with a window fixed in advance | F1, F2 | Report 04 addendum, labelled as a follow-up |
| F8 (optional GPU, Week 5 buffer) | A workload where leaving the cache can pay off, so the cost model makes decisions: shared prefixes with mixed output lengths (P5, if F4 allows it), or a hot-prefix overload. Preregister α and the expected number of diversions | F4 | Cost-aware diverts a measurable share of requests, and the effect is compared with prefix-aware |

Suggested order: F1 → F2 → F3/F4 in one sitting (about 3 hours, all local);
F5–F6 next; F7 and F8 only if you want measured confirmation before Week 5.

## What not to do

- **Don't retune α against the main results** and re-report them. α was frozen
  on simulated P2/P3; the main runs are its test.
- **Don't swap the primary metric after the fact.** The full-run p95 was
  preregistered and stays the headline. Steady-state numbers go beside it,
  labelled post-hoc, until a preregistered run (F7) measures them directly.
- **Don't re-run the principal matrix to get cleaner numbers.** The data is
  sound; the fixes are in the analysis and the wording.
- **Don't read W4 as "affinity is bad on P1".** In steady state the difference
  is 10 ms at p95 on a ~90 ms baseline, and both cache policies win clearly on
  P2 and P3.

## Decisions for you

1. Should F7 (steady-state GPU run) happen this week or wait for the Week 5
   buffer?
2. For future weeks, should the preregistration define a warm-up window up
   front? Deciding it before Week 5's runs avoids this review's post-hoc caveat.
3. Should the default α change from 0.3 to 0.1, now that 0.1 is the frozen,
   measured value? On these workloads 0.1 behaves like "never leave the
   cache", which is the useful default only until a workload like F8 shows
   otherwise.
