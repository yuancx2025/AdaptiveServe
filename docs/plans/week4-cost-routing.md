# Week 4 plan: cost-aware routing under open-loop load (v0.4)

Written December 19, 2026. Week 4 runs December 21–27. Budget: 18 hours of
active work (3 fundamentals, 2 reading, 10 implementation and GPU, 3 buffer).
Unattended Slurm time is not counted.

**Question.** When should the gateway send a request to a busy replica that
probably has its prefix cached, and when to an idle one that has to recompute
it? Week 3 answered with a fixed rule: follow the cache unless the gap is 8
requests or more. Week 4 replaces the 8 with a comparison of estimated work:
the prefill the cache saves against the work already queued on each replica.

**Proposed gate for v0.4.** No speedup is required.

1. `cost-aware` routing works. Every policy keeps a ledger of reserved work.
   The ledger goes back to zero on every request outcome: success, client
   cancel, timeout, upstream error and worker death.
2. Round robin, least-request, prefix-aware and cost-aware are compared on two
   GPUs under **open-loop** arrivals, on P2 and P3. Each run in a round gets
   the same prompts and arrival times. Predictions are committed before the
   runs.
3. At least one control: P1 (Week 3's tail-latency regression) or P4 (no
   reuse, mixed lengths). Report goodput, latency percentiles, offered and
   achieved rates, and failures.
4. Week 3's regression checks still pass in every run: predicted and counted
   cache share within 5 points per replica, and gateway CPU below 70% of one
   core.

## What I checked in the suggested plan, and what it changes

| Suggestion | What I found in the code and data | Effect on the plan |
| --- | --- | --- |
| Prefix-aware uses a fixed gap of 8 | Confirmed (`Affinity.load_gap`, `router.py`) | This is what W4-2 replaces |
| `NEEDS_INDEX` also decides who gets `affinity=` | Confirmed in `Router.__init__`. `__main__.py` also logs `affinity` for every policy in that set | W4-2 splits "needs an index" from "takes which config" |
| `--cost-bytes-per-token` default 4.0 | Wrong for our workloads. `workloads.csv` from the GPU-3 run measured **7.25 bytes per token**. So a 256-byte index block is about 35 tokens here, not the 64 that the `kvindex.py` comment assumes | The job passes the measured value. A default of 4.0 would overstate the tokens by 1.8× |
| Start with α = 1, β_p = 0.051, β_d = 1.27 | On P2/P3 that makes cost-aware leave the cached replica at a gap of **about 2 requests** (worked out below). The Week 3 simulator found 8 best on P2/P3 | α gets chosen in the simulator and is frozen before the matrix (W4-3) |
| Score includes the new request's own decode cost | That term is the same on every replica, so it can't change the choice | Leave it out of the score. Log it if useful |
| Cost-aware tests work awareness on P1–P3 | Every P1–P3 request has the same input and output length. On those workloads cost-aware is roughly prefix-aware with a different gap | Work awareness needs requests of different sizes: P4 (mixed lengths) is a gate control, not an extra |
| New `workload.py` and `cost.py` | `read_prompt` already parses the body once on the event loop. A second module would parse it again | Read `max_tokens` in the same `json.loads`. One new module, `cost.py` |
| Extend `submit.sh` so environment variables reach the job | It already passes `--export=ALL` | No change. Record each one with `write_manifest --param` |
| `summarize.py` must accept overloaded runs | The request cap is 600 s and the gateway has no admission control, so overloaded runs should still complete, only slowly | Keep the strict rule. Revisit only if the pilot shows timeouts |
| Resize the KV cache for an "ample" control | P1 already uses 61k of 192k cache tokens. A small working set gives the same ample-cache condition without restarting the engines | Drop the capacity sweep. P1 is the ample-cache control |
| P5: shared prefixes with output lengths 32/256/512 | Our JSONL files carry only `prompt`. The job sets one `--custom-output-len` for every request. Whether vLLM 0.34.0's custom dataset reads a length per row is **unverified** | PRE-1 checks it. P4 uses the random dataset's `--random-range-ratio` for mixed lengths with no new client |
| The simulator must keep the selection until completion | Confirmed. `cache_sim.simulate` builds a new `RequestState` with only `worker`. A ledger release would find no work | Fixed in W4-3 |
| Chat, RAG and agent workloads, native chat parsing | These are Week 7 | Not this week |

### Why α = 1 behaves like a gap of 2

This is arithmetic from Report 03's numbers, not a measurement. Take a P2
request with 3,264 input tokens, 3,072 of them cached on replica A, and 64
output tokens. Each request already in flight that hit the cache has reserved
192 uncached tokens of prefill and 64 of decode:

```text
work per queued request  = 0.051 × 192 + 1.27 × 64 = 9.8 + 81.3 ≈ 91 ms-equivalent
prefill saved on A       = 0.051 × 3072            ≈ 157 ms-equivalent
leave A when its gap     > 157 / 91 ≈ 1.7 requests   →  gap of 2
(with β_p = 0.07256: 223 / 95 ≈ 2.3 → gap of 3)
```

To match the gap of 8 you would need α ≈ 0.2. The reason is continuous
batching. 1.27 ms per token is a replica's aggregate decode rate, and charging
it for each reserved token assumes requests decode one after another. In fact,
up to 16 requests per replica decode in one batch, so queued decode work barely
delays a new request until the slots are full. So treat α as a parameter to
fit, not a physical constant. Reserved misses still count about 2.7× a hit, so
on P2/P3 cost-aware is close to, but not exactly, prefix-aware with gap ≈ 2/α.

## Order

| ID | What | Needs | Where |
| --- | --- | --- | --- |
| W4-0 | Set the repo to Week 4 | – | local |
| PRE-1 | Check vLLM 0.34.0's benchmark client and cache flags | – | cluster shell, no GPU |
| W4-1 | Work estimate and work ledger (no policy change) | W4-0 | local |
| W4-2 | `cost-aware` policy, flags, ADR 0007 | W4-1 | local |
| W4-3 | Simulator: open-loop arrivals, varied lengths, α sweep, predictions | W4-2 | local |
| W4-4 | Week 4 job: open-loop runs, P4, goodput and rate columns | W4-2, PRE-1 | local |
| GPU-4 | Bring-up and rate pilot | W4-4 | cluster, 2 GPUs |
| GPU-5 | Principal matrix and controls, Report 04 | GPU-4, W4-3 | cluster, 2 GPUs |

W4-3 and W4-4 touch different files and can run in parallel. Do PRE-1 on day
one: its answers decide what W4-4 has to build.

**If time runs short, cut in this order:** the moderate-rate rounds, P4's
second and third rounds, the P1 control (keep P4), then the α sweep (use the
α that matches gap 8, and say so). **Never cut:** the ledger lifecycle tests,
identical arrivals across policies, predictions before the runs, and the
cache-estimate check.

---

## W4-0: Set the repo to Week 4

- [x] `CLAUDE.md`: current week and gate to Week 4. Add a "Work ledger"
      invariant next to the routing-state rules (W4-1 states it).
- [x] `README.md`: Week 4 checklist that links this plan.

**Verify:** `make test`, `make lint`, `make smoke` pass on `main` before any
Week 4 code.

## PRE-1: Check the benchmark client on the cluster

Run this in the vLLM environment on a login or CPU node. It needs no GPU.

```bash
vllm bench serve --help | grep -E 'request-rate|burstiness|goodput|random-range-ratio|save-detailed|max-concurrency'
vllm serve --help | grep -E 'num-gpu-blocks|kv-cache-memory|block-size'
python -c "import pandas, numpy, transformers"
python - <<'EOF'
import inspect, vllm.benchmarks.datasets as d
print(inspect.getsource(d.CustomDataset.sample))
EOF
```

- [x] `--request-rate R --burstiness 1.0` gives Poisson arrivals, and the same
      `--seed` gives the same arrival times. Read where the client draws the
      gaps and what seeds it. If they are not seeded, every policy gets a
      different schedule, and W4-4 must fix that first.
- [x] `--goodput ttft:<ms> tpot:<ms>` syntax and the result-JSON key it writes.
- [x] `--random-range-ratio` exists and also varies output length.
- [x] Whether `CustomDataset` reads an output length per row. If yes, P5
      (shared prefixes with mixed outputs) needs only a generator flag. If no,
      P5 needs a replay client and moves to the stretch list.
- [x] pandas imports (it was missing in Week 3's first smoke run).

## W4-1: Work estimate and work ledger

**Idea.** Each request carries an estimate of its work. The registry adds it
when it reserves the worker and subtracts the same values on release. The
ledger runs under every policy, so overhead is equal across policies and
`/debug/workers` shows it in every run.

```python
# gateway/cost.py
@dataclass(frozen=True)
class Work:
    prefill_tokens: int   # estimated uncached input on the chosen worker
    decode_tokens: int    # max_tokens, or the default when unset
```

**Changes.**

- `kvindex.read_prompt` also reads `max_tokens` (an int ≥ 1, otherwise
  `None`) in the same `json.loads`. Add it as a field of `Prompt`.
- `WorkerState` gets `reserved_prefill_tokens` and `reserved_decode_tokens`.
  The call becomes `Registry.reserve(ws, work)`. `Registry.release(worker_id,
  work)` keeps today's never-raise rule: each counter is clamped at zero on its
  own, and an underflow is logged.
- `Selection` gets `work: Work | None`. `Router.release` reads
  `rs.selection.work`, so the work released is exactly the work reserved. No
  second copy lives anywhere else.
- Input tokens are estimated as `ceil(prompt_bytes / bytes_per_token)`.
  Prefill = input minus the cached tokens on the chosen worker.
- Requests the index can't read (chat, token IDs, malformed or over 1 MiB):
  prefill 0, decode `max_tokens` or the default. They are still counted.

Choices I made, so you can overrule them:

| Choice | Why | Alternative |
| --- | --- | --- |
| Hold all the work until `release()` (upstream end) | One release point. The Week 3 lifecycle tests already pin it | Free the prefill at the first byte: closer to reality, but a second release path to keep exactly-once |
| Ledger under every policy | Equal overhead, and Figure 4 can plot it for least-request too | Only under `cost-aware` |
| `n > 1` is treated as 1 | No benchmark sends it. Documented | Multiply decode by `n` |
| Default decode 256 when `max_tokens` is unset | A cautious guess. vLLM's own default for completions is 16, which would make long chats look free | Use 16 |

- [x] **Unit:** reserve then release returns every counter to 0. A duplicate or
      unknown release clamps and logs. A policy that raises leaves nothing
      reserved. `max_tokens` missing, zero, negative, a float or a string falls
      back to the default.
- [x] **Unit (`test_proxy.py`):** extend the release-before-final-send cases.
      When the client sees the end, both work counters are already 0 on every
      path, including the gateway's own 502 and 504.
- [x] **E2E:** cancel a stream mid-way, let the idle timer fire, and crash a
      mock mid-stream (`X-Mock-*`). After each, `/debug/workers` shows 0 reserved.
- [x] **Perf:** p99 `routing_duration_ms` stays under 1 ms with 32 KB prompts (100 sequential 32 KiB mock-backed requests on the CPU verification allocation: p99 0.684 ms; max 0.713 ms).

**Read closely:** `Registry.reserve`/`release` and how `Selection.work`
reaches `Router.release`. A leak here skews every later routing decision.

## W4-2: The `cost-aware` policy

```text
cached_i  = min(input, matched_bytes_i / bytes_per_token)
queue_i   = α × (β_p × reserved_prefill_i + β_d × reserved_decode_i)
score_i   = queue_i + β_p × (input − cached_i)
pick      = argmin score_i; ties go to the next worker in turn (rotated candidates, as now)
```

Its reasons reuse Week 3's three, so `summarize.py` and the route tables keep
working. `affinity`: the pick has the longest match. `load`: some worker had a
longer match but scored worse. `no_match`: no worker matched.

**Changes.**

- `router.py`: `cost_aware(candidates, prompt, model)`. The policy signature
  stays `(candidates, prompt)`, because the prompt now carries `max_tokens`.
  `Router.__init__` binds config per policy: `affinity=` for
  prefix-aware/prefix-hash, `model=` for cost-aware. `NEEDS_INDEX` includes
  cost-aware.
- `cost.py`: `CostModel(prefill_ms_per_token, decode_ms_per_token,
  queue_weight, bytes_per_token, default_output_tokens)`. It estimates `Work`
  and scores candidates. It rejects NaN, infinite, negative or zero values
  (zero α is allowed: it means cache only).
- `proxy.py` log fields and `/debug/workers`: estimated input, cached and
  output tokens, the winning score and its two parts. Never prompt text or
  block keys.
- `__main__.py`: `--cost-prefill-ms-per-token`, `--cost-decode-ms-per-token`,
  `--cost-queue-weight`, `--cost-bytes-per-token`, `--cost-default-output-tokens`.
- `docs/decisions/0007-cost-aware-routing.md`: the score, its units
  (ms-equivalent, not a latency forecast), why α is fitted, and what the
  ledger overstates.

The policy has no thresholds. Cost-aware needs no minimum match: a short
match saves little prefill, so the score already ignores it.

- [x] **Unit (pure policy):** equal load with different matches → more cache
      wins. Cache-rich but busy beyond break-even → the idle one wins, and one
      request short of break-even → the cache-rich one. More requests but less
      work wins. Equal scores → rotation. A down worker is never a candidate.
      With α = 0 it always follows the longest match.
- [x] **Unit:** the break-even case from the "gap of 2" arithmetic, as a test
      with those exact numbers.
- [x] **Unit (CLI):** bad coefficients exit with a clear error. Existing
      policies log `affinity` and cost-aware logs `cost`, not the other way round.
- [x] **E2E:** two caching mocks. A repeated prefix sticks while load is low.
      Holding the cache-rich mock busy with long streams diverts the next request.
      A worker with fewer but longer streams loses to one with more short streams.
- [x] **Live (`verify`):** new feature file `cost-routing.md` with those three
      drives and the 0-reserved check. Add the new fields to `routing.md`.
- [x] **Regression:** every Week 1–3 test passes unchanged, apart from the
      registry signatures.

**Read closely:** the score function and `Router.__init__`'s per-policy binding.

## W4-3: Simulator and predictions

**Changes to `benchmarks/cache_sim.py`.**

- Open-loop arrivals: Poisson gaps at a set rate from a seeded RNG, as well as
  the closed loop it has now.
- Output length per request. Bodies carry `max_tokens`.
- Keep each request's `Selection` until it finishes, and release through
  `RequestState(selection=...)`, so the simulated ledger matches the real one.
- `predict` accepts `--rate`, `--queue-weight` (a list to sweep) and the P4
  workload.

**Predictions (committed before GPU-5), labeled SIMULATED:**

- [x] Simulator: open-loop arrivals, per-request output lengths in
      `max_tokens`, goodput, P4, `predict --rates --queue-weights --csv`
      (Dec 20). Closed-loop output for the Week 3 policies is unchanged.
- [x] Sweep α ∈ {0.1, 0.2, 0.3, 0.5, 1.0} on P2/P3 at the pilot's rates.
      Choose one α by p95 TTFT on P2 and P3 only, and freeze it. P1 and P4
      then act as held-out checks on that choice.
- [x] One table per workload and rate: hit share, req/s, p50/p95 TTFT, and
      goodput for all four policies.
- [x] Note where the simulator is weak: Week 3 had throughput within 6% but
      TTFT up to 60% off. Use it to rank the α values, not to predict absolute
      tail latency.

**Hypotheses to register with the numbers:**

| Condition | Expected |
| --- | --- |
| P2/P3, high rate | Cost-aware within a few percent of prefix-aware. Round robin and least-request are overloaded on P2 (closed-loop capacity was 12.7 req/s) |
| P1 | With a small α the tail moves toward least-request, fixing Week 3's +33% p95, at under 1 pt of hits |
| P4 (no reuse, mixed lengths) | Small or no gain over least-request: per-token speed depends on how many requests share a batch, and least-request already balances that count. A null here is a real finding |
| Low rate | All reasonable policies within noise |

### Preliminary sweep (Dec 20, SIMULATED, before the pilot)

The simulator now runs open loop (W4-3's code is done), so the α grid and the
rates could be tried before any GPU time. These are **not** the registered
predictions: those come after GPU-4 freezes the rates. Engine prefill
0.07256 ms/token (it fit Week 3's measured capacities: P2 prefix-aware 20.0
req/s measured, 19.7 simulated), SLOs TTFT ≤ 1,000 ms and TPOT ≤ 40 ms, three
seeds of 1,600 requests.

```bash
python -m benchmarks.cache_sim predict --prefill-ms 0.07256 --workloads P1 P2 P3 --rates 10 14 17 \
    --policies round-robin least-request prefix-aware cost-aware --queue-weights 0 0.02 0.05 0.1 0.2 0.3 0.5 1.0
python -m benchmarks.cache_sim predict --prefill-ms 0.07256 --workloads P4 --rates 3 4 \
    --policies round-robin least-request prefix-aware cost-aware --queue-weights 0.05 0.1 0.3 1.0
```

p95 TTFT in ms (share of requests within both SLOs):

| Workload, rate | Least-request | Prefix-aware | α = 0 | α = 0.05 | α = 0.1 | α = 0.2 | α = 0.3 | α = 1 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| P2, 14 req/s | – | 2,500 (84%) | 2,421 (86%) | 2,315 (86%) | 2,316 (86%) | 2,603 (84%) | – | – |
| P2, 17 req/s | 29,469 (0%) | 4,558 (59%) | 4,371 (73%) | 4,171 (74%) | 4,163 (73%) | 4,290 (71%) | 4,659 (62%) | 9,333 (0%) |
| P3, 14 req/s | – | 671 (96%) | 707 (96%) | 581 (97%) | 587 (97%) | 684 (96%) | – | – |
| P3, 17 req/s | 4,397 (45%) | 2,103 (81%) | 2,226 (79%) | 1,834 (84%) | 1,820 (84%) | 2,247 (81%) | 2,440 (76%) | 3,278 (61%) |
| P1, 17 req/s | 1,263 (92%) | 371 (99%) | 472 (99%) | 498 (98%) | 494 (99%) | 401 (99%) | 434 (99%) | 900 (95%) |
| P4, 4 req/s | 1,480 (91%) | 1,480 (91%) | – | 1,632 (91%) | 1,632 (91%) | – | 1,632 (91%) | 1,632 (91%) |

What it suggests for the pilot and the α choice:

- **α is flat from about 0.02 to 0.1 on P2/P3, and worse from 0.2 up.** The
  default 0.3 (chosen to copy prefix-aware's gap of 8) is not the best: on P2
  at 17 req/s it keeps 62% of requests within the SLOs against 73% at 0.1. α
  = 0 is worse than a small α on P3, because with no load term at all it
  cannot break ties between two replicas that both hold the prefix. Candidate
  to freeze: **0.1**, the largest value in the flat region.
- **The high rate should be lower than the plan guessed.** At 17 req/s (85%
  of closed-loop capacity) Poisson bursts push even prefix-aware's P2 p95 to
  4.6 s. Pilot rates around 12–15 for P2/P3 are more informative.
- **P4 is null, as registered,** and cost-aware's tail is slightly worse than
  least-request's (1,632 vs 1,480 ms). Without a cache to weigh, α only
  scales the score, so every α picks the same. Balancing estimated work, not
  request count, can put more requests on one replica than its 16 sequence
  slots, and the extra ones wait for a slot.
- **The P1 hypothesis is not supported here.** Cost-aware's P1 tail is not
  better than prefix-aware's at 17 req/s. In open loop both are far better
  than least-request (371 vs 1,263 ms), the reverse of Week 3's closed-loop
  result, and the simulator does not explain why yet. Treat it as a question
  for the pilot, not a finding: the simulator's TTFT was up to 60% off in
  Week 3.

## W4-4: The Week 4 job

`deploy/slurm/week4-cost.sbatch`, built from `week3-prefix.sbatch`. Move
`workload_shape`, `policy_order` and `prefix_gateway` into `common.sh` so both
jobs share them. Week 3's job must still produce the same commands; check
with the stubbed-GPU dry run that Week 3 used.

**What changes from Week 3.**

- `RATES` replaces `CLIENTS`. Each run sends `--request-rate R --burstiness 1.0`
  with no `--max-concurrency`, so the client never throttles itself. Run names
  become `W_POLICY_rateR_rN`.
- `--goodput` with SLOs frozen before GPU-5. Proposed: TTFT ≤ 1,000 ms,
  TPOT ≤ 40 ms. Single-request TPOT at 16 sequences is about 20 ms.
- P4 uses `--dataset-name random --random-input-len 2048
  --random-output-len 256 --random-range-ratio 0.75`: inputs of 512–3,584
  tokens and outputs of 64–448, all under 4,096. Same `--seed` per round.
- The gateway gets `--cost-*` flags with `--cost-bytes-per-token` from the
  generator's measured value (`workloads.csv`), not a default.
- Manifest records rates, SLOs, α, β_p, β_d, bytes per token, and the vLLM
  bench flags.

**`summarize.py` additions.**

- Offered rate (R), achieved rate (completed ÷ duration), and how far the
  client fell behind (actual duration ÷ `num_prompts / R`).
- Goodput, and the share of requests that met both SLOs.
- Peak reserved work per replica, from the route sampler's per-second
  `/debug/workers` samples, next to vLLM's running and waiting gauges.

- [x] **Unit:** `summarize.py` on fixture JSONs with and without goodput keys.
- [x] **Live (real-hardware substitute):** the whole job ran end to end
      under open-loop arrivals with all four policies in GPU-5, in addition
      to the GPU-4 pilot. The original separate stubbed-GPU dry run was not
      independently repeated in the final audit.

## GPU-4: Bring-up and rate pilot (about 1 hour)

```bash
BRINGUP_ONLY=1 GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week4-cost.sbatch w4-bringup
GRES=$GPU_GRES_2 ROUNDS=1 REQUESTS=400 WORKLOADS="P2 P4" POLICIES="least-request prefix-aware cost-aware" \
  RATES_P2="8 12 16 20" RATES_P4="3 4 5 6" deploy/slurm/submit.sh deploy/slurm/week4-cost.sbatch w4-pilot
```

- [x] Bring-up: both replicas on distinct GPUs, 192,000 cache tokens each,
      repeated-prefix affinity, ledger at 0 after the routing check.
- [x] For each rate: did the client keep up? (achieved ÷ offered ≥ 0.98 for a
      stable policy.) Where does each policy's p95 TTFT bend upward?
- [x] Pick a **high** rate for P2/P3 near 85% of prefix-aware's capacity
      (probably 16–18 req/s), a **moderate** rate where every policy is stable
      (probably about 10), and one rate for P4.
- [x] Freeze rates, SLOs and α, then commit the predictions.

Measured GPU-4 pilot evidence and frozen selections: [preregistration](../reports/04-preregistered-predictions.md). Moderate-rate stability was confirmed in GPU-5: all four policies completed 1,600 requests, achieving approximately 7.96 req/s at 8 req/s offered.

## GPU-5: Principal matrix, controls and Report 04

| Stage | Runs | Purpose |
| --- | ---: | --- |
| Principal | P2, P3 × 4 policies × high rate × 3 rounds = 24 | The gate comparison |
| Moderate rate | P2 × 4 policies × 1 round = 4 | A load-dependent finding |
| Control P1 | 4 policies × high rate × 3 rounds = 12 | Does cost-aware fix Week 3's tail? |
| Control P4 | 4 policies × P4 rate × 3 rounds = 12 | Work awareness without cache effects |

About 52 runs at 1,600 requests. At 1.5–2.5 min of traffic plus about 1 min
of reset and restart each, that is roughly 2.5–3 hours. Split it into two
jobs (principal + moderate; controls), so a failure costs at most half. The
policy that goes first rotates each round, as in Week 3. Prefix-hash is left
out (stretch).

- [x] Every run: caches reset and confirmed, ledger 0 before and after,
      counters before and after, no health transitions, CPU samples.
- [x] Sanitize and commit the evidence. Check the cache estimates per replica (≤ 5 pp).
- [x] `docs/reports/04-cost-routing.md`: question, cost model, how α was
      chosen, predictions, setup, results (individual rounds shown, not just
      means), controls, negative results, limits, reproduction.
- [x] Figures, only for experiments that ran: p95 TTFT by policy and workload,
      goodput at the moderate and high rates, reserved work against vLLM's
      running/waiting count over time for one P3 run, P4 latency by output-length band.

**GPU-5 gate passed (Dec 20):** [Report 04](../reports/04-cost-routing.md),
[validation](../reports/week4/validation.json). All 52 cells from three
successful allocations, 83,200/83,200 complete, zero failed, CPU peak 30%,
max per-replica cache gap 0.67 pp, zero validator errors or warnings. The
first P1/P4 allocation timed out; only the identical-settings controls retry
is included. Principal and moderate were not rerun. Full CPU regression:
311 tests passed and the gateway smoke test passed on the frozen checkout.
All ten representative mock-backed feature drives passed, with clean harness
health checks before/after and cleanup of all seven processes. See
[CPU and live verification](../reports/week4/cpu-verification.md).

---

## Day by day

| Day | Hours | Work |
| --- | ---: | --- |
| Mon Dec 21 | 3 | Fundamentals (below). PRE-1. W4-0. Work the "gap of 2" arithmetic yourself before reading code |
| Tue Dec 22 | 3 | W4-1 with its tests, then W4-2's pure policy and unit tests |
| Wed Dec 23 | 3 | W4-2 wiring, flags, E2E, `verify` feature. Start W4-4. Read Preble |
| Thu Dec 24 | 3 | W4-3 α sweep and predictions. Finish W4-4 and its stubbed dry run. Submit GPU-4 |
| Fri Dec 25 | 0 | Off |
| Sat Dec 26 | 4 | Read the pilot, freeze rates, SLOs and α, commit predictions, submit GPU-5. Check the first completed runs as they land |
| Sun Dec 27 | 2 | Sanitize, summarize, Report 04, README gate |

If GPU-5 slips past Sunday, Dec 28 – Jan 3 is the roadmap's recovery buffer.
Don't start Week 5 work (admission control) to fill the wait.

## What to study

| Topic | Why it matters this week | Time |
| --- | --- | --- |
| Little's law, L = λW | Checks the open-loop runs: mean in-flight count ≈ achieved rate × mean latency. If not, something is miscounted | 45 min |
| M/M/1, W = 1/(μ − λ) | Why latency rises steeply as offered load nears capacity, and why the pilot looks for the bend | 45 min |
| Continuous batching vs. a FIFO server | Why α ≠ 1: decode work in the same batch doesn't wait in line | 60 min |
| Closed vs. open loop | Week 3's 32 clients slowed down when the system slowed. Open-loop clients don't, so overload becomes visible | 30 min |
| Preble (arXiv 2407.00023) | Load vs. locality as one cost. Compare its cost with ours | 90 min |
| NVIDIA Dynamo router docs | How a production router weighs cache overlap against active blocks. Compare it with our score | 30 min |

By Sunday you should be able to explain without notes: why least-request
ignores request size; why cost-aware reduces to a gap rule when every request
is the same size; why aggregate decode throughput overstates how long a new
request waits; and why closed-loop throughput can't be compared across
policies at a matched offered load.

## Not this week

- Freeing prefill work at the first byte, or tracking decode progress token by token.
- Confirmed (first-byte) cache hints instead of dispatch-time hints. Only add
  it as a separate ablation if open-loop runs break the 5-point check.
- KV capacity sweeps, prefix-hash in the matrix, and P5 if PRE-1 says it needs a new client.
- Chat `messages` in the index, RAG/agent traces, multi-tenant namespaces (Week 7 and later).
- Admission control and queue limits (Week 5).
