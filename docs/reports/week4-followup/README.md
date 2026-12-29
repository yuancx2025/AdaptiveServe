# Week 4 follow-up — identifying the contribution of work-aware routing

**Original GPU-5 gate: PASS.** This separate analysis is post-hoc, not a replacement for the frozen [Report 04](../04-cost-routing.md). The 52 cells and 83,200 requests remain the measured record. The P5 follow-up is a feasibility study; do not treat any simulation or pilot result as confirmatory.

## IMP-1: independent evidence audit and cold-start sensitivity

The [audit](posthoc/audit.json) independently reproduced all 52 cells' p95 TTFT and goodput from the detailed sanitized request arrays, with maximum paired relative send-time deviation 3.056 ms. The cutoff analysis aligns each policy by relative arrival, keeps the original SLO (1,000 ms TTFT / 40 ms TPOT), reports cohort size and both the selected-span and original-duration goodput denominators. All values below are means of per-round statistics, not pooled percentiles.

| Workload | Cohort | Least-request p95 | Prefix-aware p95 | Cost-aware p95 |
|---|---|---:|---:|---:|
| P1 at 13/s | Full | 471.7 ms | 122.7 ms | 108.2 ms |
| P1 at 13/s | After 30 s | 85.5 ms | 94.9 ms | 94.3 ms |
| P2 at 13/s | Full | 5,710.3 ms | 2,032.0 ms | 1,923.7 ms |
| P2 at 13/s | After 30 s | 5,449.4 ms | 103.0 ms | 99.4 ms |
| P3 at 13/s | Full | 533.9 ms | 298.0 ms | 283.5 ms |
| P3 at 13/s | After 30 s | 307.8 ms | 174.5 ms | 168.8 ms |

P1's absolute advantage over least-request is cold-start dependent. After 30 s all policies meet the SLO, and least-request has lower p95 than either cache-aware policy. P2 is different: cold-start SLO failures account for all misses of both cache-aware policies, but least-request remains in a high-queue regime, with only about 3.9% of the post-30-s cohort meeting both SLOs. Cost-aware's incremental advantage over prefix-aware is small: ~3.6 ms on this cohort, and equal SLO share. Late arrivals are **not** guaranteed to be cache-warm; these are time cutoffs, not per-request cache-hit labels.

The ideal one-copy P2 hit share is ((1,600 − 80) × 3,072)/(1,600 × 3,264) = 89.41%. Cost-aware reaches this with zero aggregate load diversions. This supports the cache-locality result, not a claim that estimating work successfully resolved a cache/load conflict. Request-level routing joins were unavailable for the original measurement.

See [cutoffs](posthoc/cutoff-aggregate.csv), [paired results](posthoc/paired-aggregate.csv), [route counters](posthoc/cells.csv), and [P2 cutoff figure](posthoc/P2-cutoffs.svg).

## IMP-2: P4 is a saturated sequence-slot regime

P4 has almost no reuse; with 16 sequence slots per replica, the mean **total running** count was 30.02 (cost-aware) and 30.00 (least-request), and total waiting was 7.75 vs 7.00. Mean absolute replica waiting imbalance was 1.39 vs 0.69 requests, consistently higher for cost-aware in all three rounds. This contrasts with the small running imbalance. The result is consistent with sequence-slot contention, not evidence of a causal mechanism on its own. Gateway in-flight and reservations are estimates; sampled engine queues are not request-level ground truth.

Cost-aware was 5.07% worse in P4 p95 TTFT (ratio of mean round p95s, matching Report 04), and 0.143 req/s worse in goodput. The mean of paired percentage changes is +4.90%, a distinct estimand. The cost model's lack of a slot-pressure term and reservation's coarse lifetime are hypotheses, not confirmed causes.

[Queue statistics](posthoc/queue-aggregate.csv) · [Queue imbalance figure](posthoc/p4-queue-imbalance.svg) · [Output-band data](posthoc/p4-band-aggregate.csv).

## IMP-3: simulator calibration is not a GPU result

The frozen P4 simulated cost-aware p95 was 16.82 s versus 4.38 s measured, under a different synthetic replay. Using recorded arrivals and output lengths as an exploratory replay, the frozen model instead **underpredicts** at 2.81 s, with goodput 3.27 vs 1.85 req/s measured. Early prefill release, decode decay and both produce respective p95 estimates 2.83, 2.73, 2.78 s; no variant justifies a production cost-model change. Sampling and simulated dispatch occupancy are not equivalent. The original engine used --max-num-seqs 16, --max-model-len 4096 and --enforce-eager; do not generalize absolute latency predictions to other configurations.

[Exploratory replay by round](p4-replay.csv). The original frozen predictions and code paths remain unchanged; no offline fit is represented as held-out evidence.

## IMP-4: mechanistic screen before any GPU spend

C0 fixed prefixes failed coverage at all three rates and seeds. C1 rotates forty prefixes every 30 seconds: incoming prefixes take the odd Zipf ranks (including rank 1); previous newcomers retain relative order in the even ranks. This makes a conflict possible before the newly hot prefix is copied to both replicas. The screen uses the real Router. Gate A requires at least 1% strict diversions in the measured cohort in at least two of three seeds, with distributed coverage; choose the lowest passing rate and stop the candidate ladder.

| Candidate, rate | Seed | Strict diversions / 1,600 | Introductions with traffic | Introductions with ≥5 requests | Entry-episode conflicts | Entry-episode diversions |
|---|---:|---:|---:|---:|---:|---:|
| C1, 6/s | 4101 | 16 (1.000%) | 169/360 | 34 | 410 | 9 |
| C1, 6/s | 4102 | 10 (0.625%) | 156/360 | 34 | 412 | 8 |
| C1, 6/s | 4103 | 17 (1.063%) | 156/360 | 30 | 312 | 15 |

The passing seeds contain diversions in all four quartiles and 8 and 9 separate epochs, none within one second after a rotation; at most one engine request was waiting at diversion dispatches. Coverage is narrow, not a robust guarantee. C1 8/s and 10/s failed; C2 was not evaluated per the screen's stopping rule. Introduction records include zero-traffic introductions, conflicts and first-copy diversions to diagnose failures. Simulation does not establish that GPU cache residency or queue behavior matches.

[All 18 simulated cells](screen/screen-summary.csv) · [Introduction summary](screen/introduction-summary.csv) · [Gate A decision](screen/gate.json).

## IMP-5: P5 pilot and decision

The exact approved bounded pilot is C1 at 6 requests/s, separate seed 5101, 60-second prelude, 400 measured requests per policy, two GPUs and a one-hour wall-time cap. The four policies are least-request, affinity-only (prefix-aware with gap 1,000,000), prefix-aware (gap 8), and cost-aware (alpha 0.1). Freeze arrivals, prompts, model, engine flags and output length per request. The real-tokenizer preparation verifies 3,264 input tokens with 3,072 shared tokens. Known output lengths via ignore_eos favor the cost-aware model; real traffic does not give exact lengths.

The opt-in gateway route evidence is bounded, contains no prompts, joins by exact request ID, and captures candidates at dispatch before reservation. Shadow rankings describe only that same state, not alternate policy trajectories. The primary future confirmatory comparison is paired cost-aware versus affinity-only on SLO goodput; the pilot is not an efficacy test. Confirmatory runs require a new affirmative gate decision.

CPU verification on Dec 21, 2026:
- Slurm 14334079: archive integrity verified, 328 regression tests passed, smoke passed, 10/10 representative live feature drives passed; 100 sequential 32 KiB cost-aware requests had p99 0.719 ms with diagnostics disabled.
- The separate 100-request open-loop replay preflight **failed** when the uninstrumented least-request arm had p50 0.797 ms, p95 1.186 ms and interpolated p99 1.368 ms (above 1 ms). All 100 requests returned OK. Do not discard this run or infer that the opt-in diagnostic caused the slowdown, since it was disabled.
- Slurm 14334088: one retry of the unchanged preflight on a CPU-only allocation with 16 CPUs (matching the planned pilot CPU budget, versus 2 on the initial audit), verifying the identical archive and prior test evidence; no threshold change. The retry completed four arms below 1 ms, then failed prefix-aware without diagnostics at p99 1.051 ms (p95 0.808 ms, max 2.766 ms; two of 100 ≥1 ms). The exact archive was verified. All five completed retry arms returned 100/100 HTTP successes. Remaining arms and tokenizer checks were not reached. **Gate: NO-GO; no GPU allocation submitted.**
- [Sanitized route timings](cpu-route-preflight.csv): diagnostics raised paired p99 by 0.081 ms for least-request and 0.106 ms for affinity-only, and neither exceeded the gate for those completed instrumented cells. Because both failures occurred with diagnostics disabled, it would be incorrect to attribute the failures to diagnostics.
- Local exploratory in-process profiling of 1,000 32 KiB picks per arm: cost-aware p50/p99 0.091/0.105 ms disabled and 0.098/0.111 ms enabled; hardware and request execution differ from the cluster, so these are **not gate evidence**. In a separately profiled cost-aware diagnostic run, read_prompt consumed 0.111 s of 0.170 s total cumulative pick time (~65%); PrefixIndex.record consumed 0.020 s (~12%), match 0.005 s (~3%). The local profile makes prompt parsing/hashing the first place to investigate, not a reason to change the cost formula.
- Slurm 14334104 (OnDemand project 44): **real-tokenizer preflight PASS**, independently of routing latency. The exact tested overlay, pinned Qwen/Qwen3-8B revision, tokenizer checksum and original engine flags were verified offline on Duke. All 734 requests (334 prelude, 400 measured) tokenize to 3,264 input tokens without added special tokens; each logical prefix has an identical first 3,072-token sequence, and different logical prefixes have distinct sequences. Measured outputs are requested at 64 tokens (292) or 384 tokens (108), with ignore_eos. The trace's measured bytes/token is 7.2585304302238605 across both cohorts. [Sanitized tokenizer evidence](tokenizer-preflight.json). The private synthetic trace stays on Duke; no prompts are exported. The tokenizer pass does not establish real-engine output correctness or close the routing-latency gate.

### Duke routing diagnosis (Dec 21, 2026)

Slurm 14334107 (OnDemand project 45) completed all eight mock-backed diagnostic arms, 200 open-loop 32 KiB requests per arm at 80 ms spacing, on the unchanged verified overlay. All requests succeeded, request IDs and selected replicas joined exactly, all work ledgers drained, and there were no invalid cells. The disposable wrapper measured the original synchronous `Router.pick()` with wall and thread CPU clocks; context-switch, minor-fault and GC counters were collected outside the timed interval. The outer gateway timing includes additional wrapper overhead, so neither that timing nor the inner clock constitutes a new latency gate. The script requested 16 CPUs; `nproc` reported 1 on an Intel Xeon E5-2640 v4 @ 2.40 GHz, but the script also sets `OMP_NUM_THREADS=1`, so this observation alone does not establish CPU affinity or a one-core allocation. Check Slurm allocation, effective cpuset/affinity and `nproc` with the OpenMP variables unset before another gate.

| Policy | Diagnostics | Gateway wall p99 (ms) | Inner pick wall p99 (ms) | Inner thread CPU p99 (ms) | Off-CPU p99 (ms) | Gateway ≥1 ms / 200 |
|---|---|---:|---:|---:|---:|---:|
| Least-request | Off | 0.899 | 0.854 | 0.848 | 0.034 | 1 |
| Least-request | On | 0.931 | 0.895 | 0.890 | 0.032 | 1 |
| Affinity-only | Off | 0.889 | 0.848 | 0.839 | 0.017 | 1 |
| Affinity-only | On | 0.999 | 0.949 | 0.944 | 0.021 | 2 |
| Prefix-aware | Off | 0.866 | 0.827 | 0.800 | 0.032 | 1 |
| Prefix-aware | On | 1.006 | 0.951 | 0.945 | 0.030 | 3 |
| Cost-aware | Off | 0.945 | 0.906 | 0.900 | 0.007 | 1 |
| Cost-aware | On | 1.042 | 0.980 | 0.962 | 0.032 | 3 |

Across all 1,600 requests, 13 had gateway wall time ≥1 ms. None of those had wall-minus-thread-CPU time ≥0.2 ms; one had an involuntary context switch and one had a GC collection in the inner pick. For example, the longest least-request pick with diagnostics on took 3.942 ms wall with 3.936 ms thread CPU (0.006 ms difference). The evidence strongly favors CPU work over descheduling within `pick()` on this node. It does not establish the exact cause of each historical outlier, rule out stalls outside `pick()`, or guarantee performance on a GPU node. Wall-minus-thread time includes timing overhead and is only an approximation of off-CPU time.

Separate in-process cProfile with a thread CPU timer (1,000 picks per arm) identifies the shared hot path. For cost-aware with diagnostics disabled, `pick` consumed 1.188 s cumulative, `read_prompt` 0.727 s (~61%), `PrefixIndex.record` 0.255 s (~21%), `json.loads` 0.078 s (inside `read_prompt`), and the cost-aware policy function only 0.056 s (~5%). With diagnostics enabled the corresponding values are 1.338, 0.729, 0.256, 0.079 and 0.058 s. A 32 KiB prompt has 128 blocks, each creating a chained BLAKE2b digest and refreshing a per-worker LRU entry on every pick. `read_prompt` plus `record` accounts for about 74–90% of pick cumulative time across arms. cProfile adds function-call overhead and cumulative measurements overlap; use these values to prioritize, not as uninstrumented latency estimates. [Routing profile metrics](route-profile-14334107.csv) · [Component profile](route-component-profile-14334107.csv). Raw per-request timing CSV, exact diagnostic scripts, logs and component profile remain in project 45.

**Next:** optimize the shared hot path, not the cost formula or thresholds. First compare low-risk loop/lookup/allocation reductions in `read_prompt` and `PrefixIndex.record` against the identical current implementation, preserving every hash key, block boundary, cache eviction/recency, request accounting, and tie-break. Profile the changes with both 32 KiB mock requests and the real tokenizer-derived prompt-size distribution. Do not retain plaintext prompt blocks in a new cache or silently reduce tracked prefixes. Verify CPU affinity and Slurm allocation on Duke, rerun the complete regression and feature audit plus the original uninstrumented open-loop preflight for all eight arms and retain the strict p99 <1 ms requirement. Tokenizer checks already passed for the unchanged trace; revalidate if the trace or tokenizer changes. No GPU allocation is authorized until the full CPU verification passes. No workload or seed change, and no confirmatory benchmark to compensate for a failed preflight.

### Index optimization and paired verification (Dec 21, 2026)

The first optimization is intentionally conservative: preallocate the rolling hash-key array, bind the digest function locally, reuse the cache mapping in `match`, and refresh already present keys without redundant assignment. `record` uses the known matching prefix only to avoid repeated checks, with a missing-key fallback; suffix membership is checked separately because non-leading keys can still be present. Both ranges retain reverse-order insertion/refresh and eviction after recording the whole prompt. No new runtime dependencies, plaintext memoization, hash algorithms, cost scoring, request-size limits, or reservation behavior changed.

Locally, 137 targeted tests passed (including 32 exact hash-chain boundary/Unicode cases and four 500-operation randomized LRU reference comparisons). All 24 paired in-process cells passed exact hash/route/work-ledger/final-LRU equality against `gateway/kvindex.py` at the frozen base. Median policy-arm change in median thread CPU time was −5.15% for repeated 32 KiB mock prompts, −3.08% for mixed 32 KiB prefixes, and −0.98% for cold 32 KiB prompts; tail changes were noisy and included regressions. These comparisons do not establish the live gate. [Local diagnostic aggregate and per-round evidence](kvindex-compare-local.json).

Slurm 14334141 (OnDemand project 46): full verification **PASS** for exact old overlay plus optimized delta (SHA-256 `d7fe756289fb5989c6fed2aa74b145772ab5d07812d1215d71aebfd4e03b71e5`). The job verified 16 allocated CPUs, 16 CPUs per task, an effective affinity count of 16 and `nproc=16` with OpenMP variables unset, on Intel Xeon E5-2640 v4. It completed the full regression suite, smoke and ten representative live drives, paired baseline/optimized comparison (including the original private real-tokenizer C1 trace), the unchanged eight-arm HTTP gate, and exact tokenizer trace revalidation.

Interim results: 364/364 regression tests passed in 64.32 s, smoke passed, and all ten representative live drives passed. The sequential 32 KiB audit reported p99 1.210323 ms (max 1.268861 ms); this is retained separately from the explicitly gated open-loop preflight. The Duke paired in-process comparison completed all 32 cells (four workloads × eight policy/diagnostic arms × three paired rounds), including the exact 734-request C1 tokenizer trace. Every cell preserved all parsed fields and hash keys, each selection including work and diagnostic evidence, final LRU order/accounting and zero drained work ledgers. The table reports median across eight arms of percentage change in median per-round summary (negative is faster); the mixed p99 regression and real-trace p99 variation are retained. [Paired aggregate](kvindex-compare-duke-summary.csv). All per-arm/per-round raw aggregates remain on Duke; no prompt text is in the exported summary.

| Workload | Median CPU p50 change | Median CPU p99 change |
|---|---:|---:|
| Repeated 32 KiB | −4.90% | −6.37% |
| Mixed 32 KiB | −1.30% | +1.72% |
| Cold 32 KiB | −1.35% | −0.55% |
| Real C1 tokenizer trace | −2.14% | −2.56% |

For real C1 cost-aware without diagnostics, CPU p50/p99 changed from 0.214444/0.276464 ms to 0.209869/0.271196 ms. With diagnostics the CPU p50/p99 changed from 0.241439/0.324677 to 0.236255/0.326881 ms. Absolute in-process times are substantially lower than the open-loop HTTP timings, so they are not a latency-gate substitute.

**Original open-loop HTTP gate: PASS**, 100 requests per arm, 800 total; all eight p99s strictly below 1 ms, all request IDs and routes joined, all outcomes OK and ledgers drained. Diagnostics-on/off produced identical live route sequences in this run; exact stateful equivalence was independently tested above. No threshold, seed, or request-shape change. The separate sequential audit outlier above 1 ms is retained as a limitation; the preregistered open-loop replay gate is the criterion for pilot submission. [Strict preflight timings](cpu-route-preflight-14334141.csv).

| Policy | Diagnostics off p99 (ms) | Diagnostics on p99 (ms) |
|---|---:|---:|
| Least-request | 0.814896 | 0.868030 |
| Affinity-only | 0.789526 | 0.871239 |
| Prefix-aware | 0.804999 | 0.876219 |
| Cost-aware | 0.836806 | 0.908735 |

The pinned tokenizer regenerated the private C1 trace and metadata byte-for-byte. The precise verified isolated-checkout SHA remains in the private CPU-verification and GPU-pilot evidence on Duke. The macOS transfer archive contained incidental AppleDouble metadata in that isolated snapshot; it did not alter Python source or benchmark configuration and is excluded from the public follow-up. The private tested snapshot is retained for reproducibility; the review branch contains the corresponding source, tests and sanitized evidence.

**Bounded pilot completed:** Slurm 14334147, Dec 21, 2026, with the final completion marker written at approximately 3:52 pm ET. Results were recovered on Dec 29 after Duke access was restored. The job independently checked the full CPU PASS marker and clean verified checkout, ran the identical tokenizer trace, and completed all four arms with the approved two-GPU, one-hour allocation (16 CPUs, 128 GiB RAM). The frozen original Report 04 remains intact. **GATE-B: NO-GO; no confirmation submitted.**

### Measured P5 feasibility result (Dec 21; audited Dec 29, 2026)

**Validity PASS, feasibility NO-GO.** The completed job wrote both [pilot-summary.csv](pilot-summary.csv) and [pilot-gate.json](pilot-gate.json), followed by its completion marker after the trace and metadata comparisons. The audit in `benchmarks/week4_pilot.py` passed the validity assertions before writing those files. An independent read of all four joined request tables, client tables, and before/after route snapshots reproduced the policy counts, percentiles, cache discrepancies and exact queue-pressure numerator/denominator. All 2,936 requests (1,600 measured, 1,336 prelude) succeeded with matching client IDs, identical paired trace ordinals/arrival offsets/output lengths, 3,264 input tokens per request, and exact requested output lengths. Maximum nominal arrival error over both cohorts was 2.347 ms; maximum paired arrival error relative to least-request was 2.008 ms (both gates 100 ms). Both workers remained healthy, and their in-flight and both reserved-work counters were zero before and after every arm.

Pinned settings: two NVIDIA RTX PRO 6000 Blackwell Max-Q GPUs (97,887 MiB each), one replica per GPU, Qwen/Qwen3-8B revision `b968826d9c46dd6066d109eabc6255188de91218`, vLLM 0.34.0, PyTorch 2.14.0+cu130, Transformers 5.22.2, Python 3.12.16; bfloat16, max model length 4,096, max sequences 16 per replica, GPU memory utilization 0.45, eager execution, TRITON_ATTN, prefix caching enabled and FlashInfer autotune disabled. Each engine reported 192,000 KV-cache tokens. Caches were reset before each arm, with the same 60 s prelude (334 requests) and open-loop seed 5101; fixed order least-request, affinity-only, prefix-aware, cost-aware. Measured output lengths were 64 (292) or 384 (108) tokens; `ignore_eos` and exact length knowledge favor the work estimator. The pilot used α=0.1, βp=0.07256, βd=1.27, and 7.2585304302238605 measured bytes/token, with TTFT ≤1,000 ms and TPOT ≤40 ms SLOs. No raw prompts, request identifiers, hostnames, GPU UUIDs, or private path contents are copied into this report.

| Policy | SLO goodput (req/s) | SLO pass | p95 TTFT (ms) | p95 TPOT (ms) | p95 E2E (s) | Strict diversions |
|---|---:|---:|---:|---:|---:|---:|
| Least-request | 5.940 | 400/400 | 288.0 | 23.79 | 7.518 | 22 (5.50%) |
| Affinity-only | 5.940 | 400/400 | 277.6 | 23.07 | 7.064 | 0 (0.00%) |
| Prefix-aware (gap 8) | 5.940 | 400/400 | 287.6 | 22.61 | 7.194 | 3 (0.75%) |
| Cost-aware | 5.940 | 400/400 | 294.0 | 24.32 | 7.174 | 4 (1.00%) |

The common measured arrival window is 67.337330 s (60 s through the final scheduled arrival + 1/6 s); SLO goodput is 400 / that span for all policies. Every arm achieves the same goodput. Cost-aware's observed p95 TTFT is 5.93% higher than affinity-only, and p95 E2E is 1.56% higher; these are descriptive comparisons from one paired round, **not** evidence of inferiority, equivalence, or a statistically significant effect. With every request meeting both SLOs, goodput has a ceiling at this offered cohort rate. The measured cohort is time-defined, not guaranteed fully warm.

#### The frozen gate

| Criterion | Threshold | Observed | Result |
|---|---:|---:|---|
| Cost-aware strict diversion count | ≥4/400 | 4 (1.00%) | PASS, exactly |
| Cost-aware temporal spread | ≥2 quartiles | 3 (counts 1/0/1/2) | PASS |
| Gap-8 departures/arrivals in common window | ≥0.95 | 1.0075 | PASS |
| Gap-8 active slot/queue pressure | ≥0.10 | 6/67 = 0.089552 | **FAIL** |
| Gap-8 final vs initial quarter waiting growth | ≤2 requests | −0.0625 | PASS |

Pressure means either replica has at least 12 running requests or any waiting requests on a paired active telemetry tick. Seven of 67 ticks would be required; only six qualified. Completions counted within the common window include prelude carryover (hence departure/arrival can exceed 1); they exclude later drain completions. Valid telemetry and stable queues do not imply sufficient pressure. Do not lower the threshold, substitute another policy's pressure, change the seed/rate, or call the pilot a confirmation.

#### Mechanism, cache and routing overhead

| Policy | Opportunities | Lower-queue conflicts | Active pressure ticks | Mean total running / waiting | Estimated / counted cache share | Max replica discrepancy (pp) | Routing p99 (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|
| Least-request | 42 | 29 | 6/67 (9.0%) | 17.03 / 0.000 | 74.38% / 74.63% | 0.379 | 0.700 |
| Affinity-only | 352 | 191 | 17/67 (25.4%) | 16.19 / 0.000 | 80.55% / 80.40% | 0.275 | 0.819 |
| Prefix-aware | 213 | 109 | 6/67 (9.0%) | 16.36 / 0.015 | 79.73% / 79.76% | 0.171 | 0.667 |
| Cost-aware | 258 | 150 | 12/68 (17.6%) | 16.56 / 0.000 | 78.74% / 78.86% | 0.473 | 0.661 |

An opportunity means the best affinity match is at least 1,024 bytes and another replica matches less; a conflict also requires a lower estimated queue cost on a lesser-match candidate. A diversion selects less matching cache than affinity-only **on the same dispatch state**. These are not counterfactual policy trajectories. Cost-aware diverted on 4 of its 150 conflicts (2.67%), four distinct episodes across three epochs; all four are joint conflict/diversion events. Cache-aware policies retained more locality than least-request in the aggregate; cost-aware counted hit share was 4.23 pp above least-request and 1.54 pp below affinity-only. Cache shares use full-arm before/after counter deltas (including prelude), weighted by gateway prompt bytes or engine query tokens, respectively; discrepancies are computed independently per replica. They do not establish per-request actual cache hits. Maximum measured waiting was one request (one gap-8 tick); none of the other policies had a sampled engine wait. All arms' peak gateway CPU was 22% of one core, below 70%, and all whole-arm routing p99s including diagnostics were strictly below 1 ms on the GPU node. This is live gateway CPU routing duration while serving real GPUs, not GPU-kernel execution time.

Descriptive GPU telemetry over the same measured window (134 observations across both GPUs per arm, matching the node timestamps to the client anchor): mean utilization 86.57%, 84.19%, 83.19%, and 84.66%, respectively; p95 100% for all. Peak memory 44,584 MiB for least-request and affinity-only, and 44,900 MiB for prefix-aware and cost-aware. High sampled utilization is compatible with free sequence slots; GPU busy time is not the frozen slot/queue-pressure criterion. The telemetry is approximately one-second sampling and cannot establish absence of all transient queues.

#### Entry-phase introduction diagnostic

Three measured rotation epochs give 120 introduction/reintroduction episodes in their first active 30 s, including the partial last epoch. Only 40 received requests in that phase; 9 received five or more. There were 249 entry-phase requests and 151 retained-phase requests. Count zero-traffic episodes in the denominator; returning prefixes need not be cold. The entry-phase counts below are from the joined trace episode/epoch/rank, not inferred physical cache evictions.

| Policy | Entry opportunities | Entry conflicts | Entry diversions | Conflicts per introduction | Episodes with conflicts |
|---|---:|---:|---:|---:|---:|
| Least-request | 28 | 18 | 17 | 0.150 | 14/120 |
| Affinity-only | 219 | 124 | 0 | 1.033 | 12/120 |
| Prefix-aware | 114 | 63 | 3 | 0.525 | 16/120 |
| Cost-aware | 175 | 111 | 3 | 0.925 | 19/120 |

The entry cohort generated conflicts, but traffic was concentrated in comparatively few introductions and queue pressure rarely rose enough to exercise the intended trade-off. Three of the four cost-aware diversions came in entry phases. The remaining one occurred in a retained phase. The simulator screen and GPU pilot both show narrow strict-diversion coverage; neither demonstrates that the work term yields an efficacy benefit.

**Evidence and reproduction:** [frozen pilot output](pilot-summary.csv), [frozen decision](pilot-gate.json), [additional sanitized aggregates](pilot-posthoc.csv) and [introduction aggregates](pilot-introductions.csv). The latter two are post-hoc descriptive calculations from the private cluster's joined/client, route snapshot, route-sample and GPU tables. Reproduce the gate with `python -m benchmarks.week4_pilot RUN_DIR` against a copy of the run directory using the tested checkout. For the post-hoc columns, filter joined rows to measured cohort; use the linear interpolated percentile in `week4_posthoc.percentile`, count opportunity/conflict/diversion flag sums and count their joint occurrences, split 400 measured rows into successive 100-row quartiles, and sum the before/after cache counter differences across replicas. Align route samples and GPU samples to the exact client `anchor_unix` plus [60, final scheduled offset + 1/rate); use only paired ticks with nonzero total gateway in-flight for the engine queue summaries. Reconstruct the entry-phase episodes with the frozen `week4_screen.trace("C1", 6, 5101, 400)` activation schedule; count measured entries at their introduction epoch (odd ranks for epochs 2–4), including zero-traffic introductions and censor the last epoch at cohort end. The private trace, full manifest, raw logs and snapshots remain on Duke. The added CSVs are aggregate-only transcriptions/recalculations, not a new raw evidence export or new GPU run.

### IMP-6/7: disposition and next work

- IMP-5 complete: valid bounded feasibility pilot, **NO-GO** for confirmation. IMP-6 is intentionally not started per the approved stopping rule, not a missing successful result. No 32-cell confirmation matrix, no rerun of C1, no claim of equivalent policies.
- IMP-7 decision: do not alter α, the production cost score, or ledger lifetime on this evidence. P4 suggests a slot-pressure limitation; P5 offers no sustained pressure or a goodput difference to justify a new production term. Retain the conservative hash/LRU optimization and opt-in diagnostic as independently verified changes.
- Proceed to the planned Week 5 admission-control work as the next milestone, rather than consume more GPU time chasing a P5 result. If a distinct mechanism study is later justified, preregister a fresh CPU screen with robust diversion coverage and a stable but genuinely pressured reference, and an SLO-sensitive offered-load regime. Do not select on observed policy wins. A larger rotating pool (C2) or growing multi-turn session prefixes (Week 7) are candidate hypotheses, not approved runs. Require a new bounded hardware pilot only after a new engineering/coverage gate and Michael's assent.
- The follow-up gate uses the completed Dec 21 verification (364 tests, ten feature drives and the eight-arm open-loop preflight) on the identical GPU-tested checkout. No gateway behavior changes were made during the Dec 29 results retrieval/reporting. The original Week 4 gate remains PASS; its 52 measured cells and 83,200 requests are not pooled with the independent P5 pilot.
