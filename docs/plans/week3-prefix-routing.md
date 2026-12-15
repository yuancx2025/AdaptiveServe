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
Extrapolating, an uncached 3,200-token prompt should take about 270 ms. If that
holds, prefix routing has much more to gain than the review assumed.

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

- [ ] Open a PR from `codex/week2-deployment` to `main` and merge it.
- [ ] `CLAUDE.md`: set the current week and gate to Week 3. Limit the "vary
      `--seed` to avoid prefix-cache hits" rule to runs that don't measure the cache.
- [ ] `README.md`: add the Week 3 checklist.

**Verify**
- [ ] `make test` (134 tests pass on that branch today), `make lint`, `make smoke`.
- [ ] `python benchmarks/week2_evidence.py experiments/raw` leaves no diff.

## GPU-1: Measure the real prefill cost

The fixed baseline script already gives every run its own seed. No new code:

```bash
INPUT_LENS="512 1024 2048 3072 3840" CONCURRENCY="1 16" deploy/slurm/submit.sh deploy/slurm/week1-baseline.sbatch w3-prefill
```

- [ ] Check that cache hits are near 0 in `vllm-metrics-prefix-cache.txt`.
- [ ] Fit milliseconds per uncached prompt token from the concurrency-1 runs.
- [ ] Compare throughput at concurrency 16 with Week 2's 789 tokens/s and
      Week 1's 870. Near 789 means cache hits explain Report 02's 9% gap.
- [ ] Correct Report 01: its length sweep is not an uncached prefill curve.

**Decision rule.** At 0.03 ms per token or more, keep the workloads below. Under
that, a cache hit is too small to see with a 4,096-token context, so add an
8k-context profile before W3-4.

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

- [ ] **Unit:** a fake client reads `in_flight` when it receives the final body
      message and must see 0. I tried this: it fails 3 of 3 on current code and
      passes 3 of 3 with the prototype.
- [ ] **Unit:** a client that stalls on the final message leaves 0 in flight and
      one `client_write_error`. All existing lifecycle cases still pass.
- [ ] **Live:** `stale_reservation.py` reports 0 stale picks in five runs, and
      the `verify` routing recipe passes.
- [ ] **Perf:** GPU-2.

**Read closely:** all of it. Weeks 3 and 4 both route on this count.

## GPU-2: Re-run least-request vs. round robin

```bash
CONCURRENCY=32 ROUNDS=3 GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week2-replicas.sbatch w3-release-fix
```

- [ ] **Prediction:** least-request lands within 1% of round robin (it was
      2.9–3.7% lower), and the gateway total never exceeds 32.
- [ ] If the gap stays, this fix was not the whole cause. Look at the GPU clocks
      in `gpu.csv` next.

## W3-2: Give the mock worker a prefix cache

Off by default. When on, it keeps an LRU of prompt blocks, charges time to first
token per uncached block, exports `vllm:prefix_cache_queries_total` and
`vllm:prefix_cache_hits_total`, and accepts `POST /reset_prefix_cache`.

**Files:** `mockworker/server.py`, `mockworker/__main__.py`,
`tests/unit/test_mockworker.py`.

- [ ] **Unit:** a repeated prefix counts hits, eviction follows capacity, reset
      clears it, and the final block is never counted as a hit.
- [ ] **Live:** sending one long prompt twice lowers the second TTFT.
- [ ] **Perf:** with the cache off, smoke timing is unchanged.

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
| Threshold starts at 8 | Lowest simulated p95 TTFT on P2 and P3 at 32 clients. SGLang's 32 would never trigger with 16 slots | 4 protects P1 better but gives up hits on P2 |
| Keep the index running under every policy | Same overhead in each condition, and least-request on P2 is the hardest test of its accuracy | Run it only for `prefix-aware` |
| Index capacity is a flag set by the job | The job already records each engine's cache size | The gateway scrapes `/metrics`, which adds a startup failure |
| Forget a worker's entries once it goes down | A restarted engine has an empty cache | Keep them and send requests to a cold cache |
| Record a prefix when the worker is picked | Simultaneous requests for a new prefix stay together | Record at first byte, which scatters them |

- [ ] **Unit:** shared, diverging and short prompts; LRU eviction; each of the
      three reasons; a down worker is never picked; its entries are forgotten.
- [ ] **E2E:** two mocks with caches. Predicted matches equal the mocks' hit
      counters, and a hot prefix spills over at the threshold.
- [ ] **Live:** new `verify` recipe. Repeats of one long prompt keep the same
      `X-Worker-ID`, and the log gives the reason.
- [ ] **Perf:** p99 `routing_duration_ms` under 1 ms at 32 clients. My probe took
      about 0.04 ms for a 16 KB prompt and 6.5 ms for an 8 MB body, so skip
      hashing above 1 MB.

**Optional:** a stateless `prefix-hash` baseline that maps the first blocks to a
worker. In simulation it matches the index's hit rate, so it shows whether the
index earns its complexity. The difference appears in tail latency.

**Read closely:** the index, the policy and the order inside `pick()`.

## W3-4: Week 3 job and evidence checks

All workloads use a 3,072-token prefix, a 192-token suffix, 64 output tokens,
32 clients and 1,600 prompts. Each replica holds 3,000 blocks of 64 tokens, or
about 62 such prefixes.

| Workload | Prefixes | What it tests | Simulated hit share, least-request → prefix-aware |
| --- | --- | --- | --- |
| P1 | 20, uniform | Control: both replicas can hold everything | 94% → 94% |
| P2 | 80, uniform | Fits across two replicas, not in one | 61% → 91% |
| P3 | 80, skewed (Zipf 1.1) | A hot prefix overloads its replica | 82% → 91% |

These shares come from a rough simulator and exclude each run's first quarter.
Measured runs include the cold start, which caps P2 at 89%. In P1 the simulator
has prefix-aware routing raise p95 TTFT (41 → 278 ms), because affinity can
overfill a replica. Expect a real cost there, and report it.

**Files:** `deploy/slurm/week3-prefix.sbatch` (policies and workloads as
parameters, so Week 4 only adds a policy), `common.sh`, a P3 prompt generator,
`benchmarks/summarize.py`, and a cleaned-up `benchmarks/cache_sim.py`.

- [ ] Reset both caches before every run, and stop if `success` is not `true`.
      This needs `VLLM_SERVER_DEV_MODE=1` on the loopback-only replicas.
- [ ] Save each engine's cache counters before and after every run.
- [ ] `summarize.py` reports predicted and engine hit share per replica and flags
      gaps over 5 points.
- [ ] P3 uses the `custom` dataset with `--skip-chat-template`. Without that flag
      vLLM rewrites the prompts.
- [ ] **Live:** the evidence path runs end to end on two caching mocks.
- [ ] **Perf:** gateway CPU stays below the 70%-of-one-core limit from Week 2.

## GPU-3: Measured comparison and Report 03

- [ ] Re-run the simulator with GPU-1's prefill cost. Commit the predictions in
      `docs/reports/03-prefix-routing.md` before submitting.
- [ ] Bring-up run first, then P1–P3 × least-request and prefix-aware × 3 paired
      rounds (18 runs), alternating order.
- [ ] If the hash baseline exists, add it on P2 and P3 (6 more runs).
- [ ] Report hit share, TTFT, throughput, requests per replica, reason counts and
      the index-versus-engine table. Sanitize, then commit.

## Not this week

- Round robin and cost-aware columns: Week 4's four-policy comparison.
- Exact KV-cache events from vLLM (in the original 8-week plan). The README now
  commits to an approximate index that never copies vLLM's hashes.
- Chat `messages`, multi-turn traces, retries, admission control.

## Still unproven

- The 270 ms prefill estimate, until GPU-1.
- That the stale count caused least-request's 3% loss, until GPU-2.
- Every simulated number above. The simulator approximates vLLM's scheduling.

The probe scripts behind these numbers are in `runs/week3-prep/`, which is
gitignored and exists only in this worktree.
