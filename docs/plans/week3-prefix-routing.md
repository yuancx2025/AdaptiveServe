# Week 3 plan: approximate prefix-aware routing (v0.3)

Written December 15, 2026. Week 3 runs December 14–20.

**Goal.** Send a request to the replica that probably already holds its prompt
prefix, unless that replica is too busy. Then prove on two real GPUs that the
gateway's guess about each cache matches what vLLM reports.

**Proposed gate for v0.3.** No speedup is required.

1. On two real replicas, requests that share a prefix go to the replica that
   holds it, and go elsewhere when the load gap reaches the threshold.
2. In every measured run, the gateway's predicted hit share for each replica is
   within 5 percentage points of vLLM's. A larger gap is explained in the report.
3. Least-request and prefix-aware routing are compared on three workloads, with
   predictions written before the GPU runs.

## What I checked, and what it changes

| Claim in the prep review | What I found | Effect on the plan |
| --- | --- | --- |
| `main` is missing PRs #8 and #9 | Confirmed. `codex/week2-deployment` merges into `main` without conflicts, and the gateway code is identical on both | W3-0 comes first |
| Stale reservations are real | Confirmed, including on your GPUs: the Week 2 samples show gateway totals of 41, 34 and 33 in flight with only 32 clients | W3-1 comes before any routing work |
| 195–207 of 448 picks were affected | Depends on timing. Four runs on this Mac gave 26, 68, 53 and 224 | Don't quote a rate |
| Regression test: a sequential keep-alive client sees 0 in flight | It can't catch the bug here: 0 of 300 on the **unfixed** code | Use a deterministic test instead (W3-1) |
| Prefill costs about 70 ms for a 3.2k-token request | Probably far too low. The Week 1 sweep reused one seed, so each prompt extended the previous run's cached prompt. Replayed prompts would give 219,520 cache hits, and vLLM counted 218,816 | Re-measure before sizing anything (GPU-1) |
| Report 02's guess: the client sends its next request at `[DONE]` | No. vLLM 0.34.0's client reads to the end of the body | Releasing when the upstream body ends is early enough |
| `prefix_repetition` may not interleave prefixes | It shuffles by default | Usable for P1 and P2 as is |

The prefill point matters most. The "3,072-token" requests had about 2,048
tokens cached, so their 103 ms covers roughly 1,024 tokens of prefill.

**Updated December 15.** The cache on/off pair in PR #11 gives a measured cost:
0.051 ms per uncached token under load, so about 165 ms for 3,200 tokens. My
first extrapolation (270 ms) was too high, and the review's 70 ms too low.
Predictions now come from a simulator checked against the Week 2 runs; see
[Report 03](../reports/03-prefix-routing.md), which replaces the simulated
numbers this plan first had.

## Order

| ID | What | Needs | Where |
| --- | --- | --- | --- |
| W3-0 | Land Week 2 on `main`, set the repo to Week 3 | – | GitHub |
| GPU-1 | Measure the real prefill cost | – (the script on `main` works today) | cluster, 1 GPU |
| W3-1 | Free the worker slot before the client sees the end | W3-0 | local |
| GPU-2 | Re-run least-request vs. round robin | W3-1 | cluster, 2 GPUs |
| W3-2 | Give the mock worker a prefix cache | W3-0 | local |
| W3-3 | Prefix index and prefix-aware policy | W3-1, W3-2 | local |
| W3-4 | Week 3 job and evidence checks | W3-3, GPU-1 | local |
| GPU-3 | Measured comparison, Report 03 | W3-4 | cluster, 2 GPUs |

W3-1 and W3-2 touch different files and can run in parallel. Submit GPU-1
first, because queue time overlaps with the local work.

If time runs short, cut in this order: the hash baseline, P3, then GPU-2 as a
separate job. Don't cut the index-versus-engine check. It is the gate.

---

## W3-0: Land Week 2 on `main`

- [x] Open a PR from `codex/week2-deployment` to `main` and merge it.
- [x] `CLAUDE.md`: set the current week and gate to Week 3. Limit the "vary
      `--seed` to avoid prefix-cache hits" rule to runs that don't measure the cache.
- [x] `README.md`: add the Week 3 checklist.

**Verify**
- [x] Tests (200 passed on merged Week 3), lint and smoke.
- [x] `python benchmarks/week2_evidence.py experiments/raw` leaves no diff.

## GPU-1: Measure the real prefill cost

The fixed baseline script already gives every run its own seed. No new code:

```bash
INPUT_LENS="512 1024 2048 3072 3840" CONCURRENCY=1 deploy/slurm/submit.sh deploy/slurm/week1-baseline.sbatch w3-prefill
```

- [x] Check that cache hits are near 0 in `vllm-metrics-prefix-cache.txt`.
- [x] Fit milliseconds per uncached prompt token from the concurrency-1 runs.
- [x] Explain Report 02's 9% gap: PR #11 measured 851 tokens/s with the cache
      on and 783 with it off.
- [x] Correct Report 01: its length sweep is not an uncached prefill curve.

**Decision rule.** At 0.03 ms per token or more, keep the workloads below. PR
#11 measured 0.051, so this job now confirms the cost instead of deciding it.

## W3-1: Free the worker slot before the client sees the end

**Cause.** `_relay` sends the final body message first, and `_finish` releases
the slot later. A client can send its next request in between, so
least-request sees a false 16/16 tie and may pick the full replica.

**Change.** Split the two jobs that `release` does today. Free the slot once,
when the upstream body ends and before the final send. Record the outcome in
`_finish`, as now. The prototype does both early, so a failed final write would
be counted as `ok`.

**Files:** `gateway/proxy.py`, `router.py`, `registry.py`,
`tests/unit/test_proxy.py`, ADR 0005, the routing rule in `CLAUDE.md`, and
Report 02's `[DONE]` hypothesis.

- [x] **Unit:** on every path, the client must see 0 in flight when it receives
      the end of the response. Four cases failed before the fix, including the
      gateway's own 502 and 504, which the prototype missed.
- [x] **Unit:** a client that stalls on the final message leaves 0 in flight and
      one `client_write_error`. All existing lifecycle cases still pass.
- [x] **Live:** 0 of 448 stale picks in five runs (43–105 without the fix), and
      the `verify` routing recipe passes.
- [x] **Perf:** GPU-2.

**Read closely:** all of it. Weeks 3 and 4 both route on this count.

## GPU-2: Re-run least-request vs. round robin

```bash
CONCURRENCY=32 ROUNDS=3 GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week2-replicas.sbatch w3-release-fix
```

- [x] **Prediction checked:** least-request lands within 1% of round robin (it was
      2.9–3.7% lower), and the gateway total never exceeds 32.
- [ ] If the gap stays, this fix was not the whole cause. Look at the GPU clocks
      in `gpu.csv` next.

## W3-2: Give the mock worker a prefix cache

Off by default. When on, it keeps an LRU of prompt blocks, charges time to first
token per uncached block, exports `vllm:prefix_cache_queries_total` and
`vllm:prefix_cache_hits_total`, and accepts `POST /reset_prefix_cache`.

**Files:** `mockworker/server.py`, `mockworker/__main__.py`,
`tests/unit/test_mockworker.py`.

- [x] **Unit:** a repeated prefix counts hits, eviction follows capacity, reset
      clears it, and the last token is never counted as a hit.
- [x] **Live:** sending one long prompt twice lowers the second TTFT (434 → 23 ms).
- [x] **Perf:** with the cache off, smoke timing is unchanged.

## W3-3: Prefix index and prefix-aware policy

**Index (`gateway/kvindex.py`).** One LRU of block hashes per worker. Each hash
covers its block and everything before it, so counting leading matches gives the
shared prefix length. Hash the `prompt` string of `/v1/completions` as bytes and
drop the last partial block. Other request shapes get no match and use
least-request.

**Policy.**

```text
if the in-flight gap between workers >= threshold:  least-request   (reason: load)
elif some worker matches enough leading blocks:     longest match   (reason: affinity)
else:                                               least-request   (reason: no_match)
```

**Order inside `pick()`:** hash, match, choose, record in the index, reserve.
Reserving stays last, with no `await`.

**Files:** `gateway/kvindex.py` (new), `router.py`, `proxy.py` (log fields),
`__main__.py` (flags), tests, ADR 0006, the `verify` routing feature.

Choices I made, so you can overrule them:

| Choice | Why | Alternative |
| --- | --- | --- |
| Threshold starts at 8 | Lowest simulated p95 TTFT on P2 and P3 at 32 clients. SGLang's 32 would never trigger with 16 slots | 2 or 4 protects P1 better but gives up hits on P2 |
| Keep the index running under every policy | Same overhead in each condition, and least-request on P2 is the hardest test of its accuracy | Run it only for `prefix-aware` |
| Index capacity is a flag set by the job | The job already records each engine's cache size | The gateway scrapes `/metrics`, which adds a startup failure |
| Forget a worker's entries once it goes down | A restarted engine has an empty cache | Keep them and send requests to a cold cache |
| Record a prefix when the worker is picked | Simultaneous requests for a new prefix stay together | Record at first byte, which scatters them |

- [x] **Unit:** shared, diverging and short prompts; LRU eviction; each of the
      three reasons; a down worker is never picked; its entries are forgotten.
- [x] **E2E:** two mocks with caches. Predicted matches equal the mocks' hit
      counters, and a hot prefix spills over at the threshold.
- [x] **Live:** new `verify` recipe. Repeats of one long prompt keep the same
      `X-Worker-ID`, and the log gives the reason.
- [x] **Perf:** p99 `routing_duration_ms` was 0.08 ms at 32 clients with 16 KB
      prompts (limit 1 ms). Bodies above 1 MiB are not hashed.

**Also built:** the stateless `prefix-hash` baseline, which maps the first blocks
to a worker. It shows whether the index earns its complexity.

**Read closely:** the index, the policy and the order inside `pick()`.

## W3-4: Week 3 job and evidence checks

All workloads use a 3,072-token prefix, a 192-token suffix, 64 output tokens,
32 clients and 1,600 prompts. [Report 03](../reports/03-prefix-routing.md) has
the workloads and the predictions.

**Changed from the first version.** One generator (`benchmarks/prefix_workload.py`)
writes all three workloads, instead of `prefix_repetition` for two and a custom
file for the third, so they differ only in prefix count and popularity.

**Files:** `deploy/slurm/week3-prefix.sbatch` (policies and workloads as
parameters, so Week 4 only adds a policy), `common.sh`,
`benchmarks/prefix_workload.py`, `cache_sim.py`, `route_sampler.py`,
`summarize.py`.

- [x] Empty both caches before every run, and stop if vLLM does not confirm it.
- [x] Save each engine's cache counters before and after every run.
- [x] `summarize.py` reports predicted and counted hit share per replica and warns
      about gaps over 5 points.
- [x] Prompts bypass the chat template (`--skip-chat-template`).
- [x] **Live:** the whole job script runs end to end with stubbed GPU tools and
      two caching mocks.
- [x] **Perf:** gateway CPU peaked at 34% of one core in the measured GPU-3
      windows, below the 70% limit from Week 2.

## GPU-3: Measured comparison and Report 03

- [x] Commit the predictions in Report 03.
- [x] If GPU-1 disagrees with 0.051 ms per token, add a second prediction table
      (`python -m benchmarks.cache_sim predict --prefill-ms <measured>`).
- [x] Complete bring-up and the 27-trial matrix on two GPUs. Slurm job
      `14305127` finished in 1 hour 6 minutes. All 43,200 requests completed.
- [x] Report hit share, TTFT, throughput, requests per replica, and routing
      reasons. Sanitize and commit the evidence.
- [x] Check every predicted-versus-counted replica pair. All 54 passed the
      5-percentage-point limit. The worst gap was 0.63 points.
      [Report 03](../reports/03-prefix-routing.md#gpu-3-matrix)

## Not this week

- Round robin and cost-aware columns: Week 4's four-policy comparison.
- Exact KV-cache events from vLLM (in the original 8-week plan). The README now
  commits to an approximate index that never copies vLLM's hashes.
- Chat `messages`, multi-turn traces, retries, admission control.

## Questions after the gate

GPU-1 measured the low-load prefill slope. GPU-2 showed near-parity after the
slot fix, with throughput 0.46% below round robin on average. GPU-3 validated
aggregate cache estimates for the tested prompts and cache settings. Per-request
cache accuracy, behavior under open-loop traffic, and other prompt formats
remain open.
[Measured results](../reports/03-prefix-routing.md#results)
