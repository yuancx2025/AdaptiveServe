# Week 5 plan: a request limit and failure handling (v0.5)

Written December 23, 2026. Cut down on December 29: 14 GPU runs instead of 24, one
new setting for the limit instead of two, and no tuning. Budget: the 12 hours left
this week (1 reading, 8 implementation, 3 GPU and report). Unattended Slurm time is
not counted.

**Question.** What should the gateway do with a request it cannot serve well? Either
the replicas are full, and one more request makes everyone late. Or the chosen
replica has died, and the other one could have answered. Today the gateway accepts
everything in the first case and returns an error in the second.

**Proposed gate for v0.5.** No improvement is required.

1. A dead replica costs only the streams it had already started. While the other
   replica is up and has room, no request fails because its connection was refused.
   A stream that has started is never retried.
2. No replica ever holds more requests than the limit. A request that does not fit
   gets a `429` at once and reserves nothing.
3. On two GPUs, `cost-aware` is compared with and without the limit, on P2 and P4,
   with the same prompts and arrival times and predictions committed first. Goodput,
   the share rejected and latency are always reported together.

In every run, the earlier checks still pass: ledger back to zero, cache estimate
within 5 points per replica, gateway CPU below 70% of one core.

## Why this week

**The limit matters only above capacity.** Two replicas have a fixed speed. When
requests arrive faster, the queue grows and everyone waits. Week 4's pilot measured
it (P2, cost-aware, 400 requests per run):

| Offered req/s | Served req/s | Median wait for the first token | Goodput |
| ---: | ---: | ---: | ---: |
| 8 | 7.8 | 0.08 s | 6.8 |
| 16 | 15.3 | 2.6 s | 2.5 |
| 20 | 15.1 | 5.5 s | **0.0** |

Routing cannot fix the last row, because both replicas are full. Only sending less
can.

**Failure handling matters at any load.** In Week 2's kill drill, 12 requests got a
`502` while the other replica was healthy. The two problems also meet: if one replica
dies at 13 req/s, the other can serve about 10, so it is overloaded.

## What I checked, and what it changes

Sources: the code, the committed evidence, the vLLM 0.34.0 source from PyPI, and
throwaway scripts against two mock workers.

| Assumption | What I found | Effect on the plan |
| --- | --- | --- |
| A dead replica affects half the requests | Only under round robin. Its in-flight count stays at 0, so least-request keeps choosing it: 27 of 30 requests failed before exclusion, against 15 for round robin and 26 for cost-aware (mocks, 10 req/s) | Take a worker out on its first refused connection (W5-1) |
| Any `ConnectError` means that the worker is gone | httpx raises the same class when the **gateway** runs out of file descriptors | Mark down only when the cause is `ConnectionRefusedError` |
| Retries are safe until the first byte (ADR 0002, 0003) | Too generous. The gateway relays the status line before prefill, and `test_status_line_is_sent_before_the_first_token` requires that | Retry only before the **status line**. Correct both ADRs |
| Bounded overload needs a queue in the gateway | A shared queue loses the cache. Whichever replica frees a slot takes the next request, so P2's hits fall from 91% to 62% (SIMULATED) | No gateway queue. vLLM's own waiting line, kept short by the limit, is the queue |
| vLLM accepts everything | It has `--max-num-queued-reqs`, off by default, which answers `503` before the stream starts | Keep the limit in the gateway, which knows both replicas and their caches. Treat a worker's `503` as "try the other one" |
| `summarize.py` can read these runs | It fails any run with a rejected request | A planned run may declare that rejections are allowed (W5-4) |

**Prototype.** With a mark-down on refusal and one retry, the 15, 27 and 26 failures
above became **0**. The five streams already running on the killed mock were still
cut, as they should be.

### The limit is 18

Arithmetic from measured rates. A replica runs 16 sequences, so with `k` requests
waiting ahead, a new one starts after about `k` slots free up. To get a first token
within 1,000 ms:

```text
P2  10 req/s per replica → a slot frees every 100 ms; a full miss takes 237 ms to prefill
    k ≤ (1000 − 237) / 100 ≈ 7   → limit 23
P4  2.45 req/s per replica → every 410 ms; an average prompt takes 149 ms
    k ≤ (1000 − 149) / 410 ≈ 2   → limit 18
```

One number has to follow the slower workload: **18**. The simulator agrees, so there
is no sweep this week.

Goodput in req/s (share rejected), SIMULATED, `cost-aware` at α = 0.1, five seeds.
These are not the registered predictions:

| When the chosen replica is full | P2 at 13 | P2 at 20 | P4 at 6 | One shared prefix at 20 |
| --- | ---: | ---: | ---: | ---: |
| No limit (today) | 11.57 (0%) | 12.70 (0%) | 0.31 (0%) | 19.84 (0%) |
| Use the other one if it has room | 11.75 (3%) | 14.60 (20%) | 3.71 (21%) | 19.51 (2%) |
| Always reject | 12.09 (3%) | 17.35 (10%) | 3.93 (21%) | 11.88 (**40%**) |
| **Use the other one if it is under half the limit, else reject** | 12.10 (3%) | 17.39 (10%) | 3.93 (21%) | 19.51 (2%) |

Moving a request to the other replica makes that one compute the prefix again, so it
only pays when the other one is quiet. Never moving wastes a replica when all traffic
shares one prefix. "Half the limit" does both jobs and needs no second setting.

Expect the direction to hold on GPUs and the gain to shrink. In Week 4 the simulator
was far too pessimistic about P4 without a limit (p95 16.9 s against 4.2 s measured).

## Order

| ID | What | Needs | Where |
| --- | --- | --- | --- |
| W5-0 | Set the repo to Week 5 | – | local |
| W5-1 | Take a worker out on a refused connection | W5-0 | local |
| W5-2 | One retry on the other worker, before the status line | W5-1 | local |
| W5-3 | The limit and `429`, ADR 0009 | W5-2 | local |
| W5-4 | Predictions and the Week 5 job | W5-3 | local |
| GPU-7 | Bring-up and two kill drills | W5-4 | cluster, 2 GPUs |
| GPU-8 | 14 runs, limit on and off, Report 05 | GPU-7 | cluster, 2 GPUs |
| W5-5 | Show it on the dashboard | W5-3 | local |

This builds from `main`. It does not use PR #18 or #19, and Week 5 gets the first GPU
session.

**If time runs short, cut in this order:** W5-5, P2 at 13 req/s, the second drill, the
third round of P4. **Never cut:** the lifecycle tests with two attempts, the check that
a started stream is not retried, and predictions before the runs.

---

## W5-0: Set the repo to Week 5

- [x] Decide on PR #23 (the dashboard) first (merged December 29). It changes `proxy.py`, `registry.py` and
      the mock worker, so merging it before W5-1 saves a conflict later. It also fixes
      a `502` on idle connections, and its mock can queue like vLLM
      (`--max-running`), which the tests below can use.
- [x] `CLAUDE.md`: current week and gate. The retry rule becomes "before the status
      line" (W5-2). Add an admission invariant (W5-3).
- [x] `README.md`: Week 5 checklist that links this plan.

**Verify:** `make test`, `make lint` and `make smoke` pass before any Week 5 code.

## W5-1: Take a worker out on a refused connection

A refused connection means that nothing is listening. Waiting for two failed probes
only gives a least-loaded policy 3 seconds to keep choosing it.

- `Registry.record_refused(worker_id)`: an `up` worker goes `down` at once, with reason
  `refused`. It counts as a health transition, so the prefix index forgets that worker's
  cache. One good probe brings it back, as now.
- The proxy calls it only when the exception's causes include `ConnectionRefusedError`.

- [x] **Unit:** a refusal takes the worker down with one transition, and a second one
      adds nothing. A `ConnectError` caused by `OSError` 24 (no file descriptors) changes
      no worker's health.
- [x] **E2E:** kill one of two mocks under each policy. Only requests that were already
      connecting meet the dead worker. (Without the change, 5 of 10 failed under every
      policy.)

**Read closely:** the cause check. If it is wrong, a gateway that runs out of file
descriptors reports that every replica died.

## W5-2: One retry, before the status line

If an attempt fails before the client has been sent a status line, try once on the other
worker.

| What happened | Retry? | Why |
| --- | --- | --- |
| Connection failed, or reset before the worker's headers | yes | The client has seen nothing |
| `503` from the worker | yes | vLLM sends it when its queue is full, before starting |
| Any other status, `500` included | no | Relay it: the request itself may be the cause |
| Idle timer or request cap | no | The client has already waited |
| Anything after the status line | **never** | Truncate, as today |

- `proxy.py`: up to two attempts inside **one** request cap and one disconnect watcher.
  Each attempt picks, reserves, releases, and is recorded on its own worker.
- `Picker.pick(scope, body, exclude=frozenset())`. Still no `await`, reservation still
  last. A pick with an excluded worker has the reason `retry`.
- With no other worker, the client gets the first error unchanged.
- Log fields `attempts` and `first_worker`, still one line per request.
- `--retries N` (0 or 1, default 1). ADR 0002 and 0003 say "before the status line".

The status line stays early, so a request that is still in prefill on a dying replica is
lost. That was 7% of the time requests spent in Week 4's cost-aware runs after the
warm-up. Holding it back would save those, but it would also send a request that crashes
one engine to the second.

- [x] **Unit (`test_retry_lifecycle`):** refused then `ok`, `503` then `ok`, both
      refused, and a client that leaves during the second attempt. Each time both workers
      end with 0 in flight, 0 reserved work and one outcome per attempt, and `stream_end`
      runs once.
- [x] **Unit:** a worker that sends headers and then dies is not retried. Two attempts
      together end at one request cap.
- [x] **E2E:** the kill test again, now with no `502` from refused connections. (With
      real processes and `SIGKILL`: 0 under round robin, least-request and cost-aware,
      from 15, 27 and 26.)
- [x] **Live (`verify`):** update `upstream-failures.md` and `health.md`.

**Read closely:** the attempt loop. `slot_held` and `_finish` assume one reservation per
request today.

## W5-3: The limit

```text
chosen = policy(workers that are up)              the policies do not change
chosen is under the limit                      →  use it
the other one is under half the limit          →  use that, reason "spill"
else                                           →  429, reserve nothing
```

- `gateway/admission.py`: one pure function over the candidates. `Router.pick()` calls it
  between the policy and the reservation.
- `--max-in-flight N`, default 0 (no limit), so earlier commands behave as before.
- `Outcome.REJECTED`, status `429`, `Retry-After: 1`. A retry that finds the other worker
  full also gets `429`. `503` still means that no worker is up.
- `/debug/workers` shows the limit and the number rejected. `/readyz` stays `200` when
  every worker is full, because full is not broken.
- `docs/decisions/0009-admission-control.md`: why no queue, why "half", why a count and
  not tokens, why `429`.

- [x] **Unit (pure function):** room, spill, reject, and the exact boundaries. A down
      worker is never a spill target.
- [x] **Unit:** a rejection changes nothing: no in-flight count, no ledger, no index
      entry. The client gets `429` with `Retry-After` and the request ID.
- [x] **E2E:** 100 requests, 24 at a time, two slow mocks, limit 4. No mock ever sees more than
      4, and accepted + rejected = 100. All traffic on one prefix uses both workers.
- [x] **Live (`verify`):** new feature file `admission.md`.
- [x] **Perf:** routing p99 stays under 1 ms with 32 KB prompts. (0.17 ms with and without
      the limit, in process on a cloud container. A rejection with every worker full: 1 µs.)

**Read closely:** `pick()` from the policy to the reservation. With an `await` in between,
two requests could take the last slot.

## W5-4: Predictions and the Week 5 job

- [x] `cache_sim.simulate` takes the limit, through the real `gateway.admission`. Without
      one, its output does not change.
- [x] **Commit the predictions** before GPU-8, labeled SIMULATED, for the loads below,
      with and without the limit
      ([design and predictions](../reports/05-preregistered-predictions.md)). The same
      commit fixes the window: requests sent **after the first 30 s** are the primary
      result, and the full run is shown beside them.
- [x] **P2 runs at 24 req/s, not 20** (changed December 29, before any run). Two replicas
      serve about 20. At exactly that rate the arm without a limit does well or badly by
      luck: 15.4 to 19.4 in goodput over six simulated seeds, once better than with the
      limit. At 24, all six pairs agree.
- [x] `deploy/slurm/week5-admission.sbatch`, from `week4-cost.sbatch`: `LIMITS="off on"`
      replaces `POLICIES`. 120 s per P2 run and 150 s per P4 run. Keep P4 under about 270 s:
      beyond that, runs without a limit would start to hit the 60 s idle timer.
- [x] `summarize.py`: a run whose plan declares `max_in_flight` passes when completed +
      rejected equals the plan and the client's count of `429` equals the gateway's. Fails if a replica went
      over the limit.
- [x] `sanitize.py`: keep only the last line of each entry in `errors`. For a broken
      connection, vLLM's client stores a whole traceback there, with cluster paths.
- [x] **Unit:** fixtures for both scripts. **Live:** a dry run with stubbed GPU tools and
      two mocks. (December 29: bring-up, both drills and a short matrix, all exit 0. On the
      mocks no engine passed 18 requests, drill 1 gave no `502` and 3 cut streams, and
      drill 2 gave no `502`, 3 cut streams and 31 rejections of 390.)

| Condition | Expected |
| --- | --- |
| P2 at 13, below capacity | No difference after the warm-up |
| P2 at 24, above capacity | About 21 with the limit and 0 without, at a lower throughput |
| P4 at 6, above capacity, large requests | About 4 with the limit. Without it the simulator says 0, which is probably too pessimistic. About 1 request in 5 rejected |

## GPU-7: Bring-up and two kill drills

- [x] **Bring-up:** 40 requests at once with the limit on. vLLM's running + waiting never
      passes 18 on either replica.
- [x] **Drill 1, Week 2's kill again:** least-request, 4 req/s, no limit. Week 2 had 12
      responses with `502` and 3 cut streams. Expect 0 and about 3.
- [x] **Drill 2, a kill under load:** P2 at 13 req/s, `cost-aware`, limit 18. Expect `429`
      for what the survivor cannot take, and first tokens within 1 s for what it accepts
      once its cache has filled.

## GPU-8: Limit on and off, and Report 05

| Stage | Runs |
| --- | ---: |
| P2 at 24 req/s, on/off × 3 rounds | 6 |
| P4 at 6 req/s, on/off × 3 rounds | 6 |
| P2 at 13 req/s, on/off × 1 round | 2 |

14 runs, about one hour with bring-up, going by Week 4's run times.

- [x] Every run: caches reset, ledger 0 before and after, no health transitions, client and
      gateway rejections equal.
- [ ] Sanitize and commit the evidence. Read the `errors` entries first. (Only summaries
      so far. Missing: per-request results, route samples and snapshots, drill tables.)
- [x] `docs/reports/05-admission-control.md`: the rule, predictions, results per round,
      drills, limits, reproduction. One figure: requests in time, late and rejected, as
      shares of what was sent.

**Gate passed (December 29):** [Report 05](../reports/05-admission-control.md). 14 of 14 runs
valid, and no `502` in either drill. Drill 2 went differently than expected above: the
survivor rejected about half of the requests, not a quarter, because the plan forgot that
half of the cache is lost with a replica.

**How to read it.** Rejecting work always makes the rest look faster. So a rejection counts
as a miss in goodput, and no latency is shown without the share rejected beside it.

## W5-5: Show it on the dashboard

PR #23 already has the dashboard. It lists what Week 5 has to add:

- [x] `adaptiveserve_worker_limit` and the limit's line in panel 4 (replica load).
- [x] `adaptiveserve_retries_total` and the retries in panel 11, by the replica that
      failed. As requests per second and not as a share: a share needs a second axis.
- [x] `rejected` as its own band in panel 1, instead of "not served".
- [x] `rejected`, `spill` and `retry` appear as outcomes and reasons without a change.
      They do. `spill` and `retry` still needed a color.
- [x] Run the overload drill with and without the limit, and take one screenshot of each
      ([runbook](../runbook.md#practice), mock workers).

---

## Day by day

| Day | Hours | Work |
| --- | ---: | --- |
| Wed Dec 30 | 3 | W5-0, W5-1, start W5-2 |
| Thu Dec 31 | 3 | Finish W5-2. Start W5-3 |
| Fri Jan 1 | 0 | Off |
| Sat Jan 2 | 4 | Finish W5-3. W5-4: predictions, job, dry run. Submit GPU-7, then GPU-8 |
| Sun Jan 3 | 2 | Report 05, README gate. W5-5 if there is time |

If it slips, use January 4–10. Most of Week 6 is already built in PR #23.

## What to study (1 hour)

| Topic | Why it matters this week |
| --- | --- |
| Google SRE book, "Handling Overload" | Why serving fewer requests can serve more users |
| Little's law as a limit | L = λW turned around: fix L, and the wait is bounded whatever the arrival rate |

By Sunday you should be able to explain without notes: why throughput can stay high while
goodput is zero; why least-request makes a dead replica worse; and why a retry is safe
before the status line but not after it.

## Not this week

- Tuning the limit, a separate spill setting, or a limit in tokens.
- P3 in the GPU matrix, and calibrating the simulator on P4.
- Taking a worker out after several `5xx` in a row. vLLM's own `/health` already fails
  when its engine dies.
- A replica that hangs instead of dying. A frozen mock was excluded after 5.0 s, but the
  requests already sent to it waited for the idle timer (60 s by default).
- A queue in the gateway, per-tenant limits, priorities, hedged requests.
- Retuning α or the load gap.
