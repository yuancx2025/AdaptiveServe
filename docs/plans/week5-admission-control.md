# Week 5 plan: admission control and failure handling (v0.5)

Written December 23, 2026. Week 5 runs December 28 – January 3. Budget: 18
hours of active work (3 fundamentals and reading, 3 buffer for Week 4's
corrections, 9 implementation, 3 GPU and report). Unattended Slurm time is not
counted.

**Question.** What should the gateway do with a request it cannot serve well?
There are two cases. The replicas are full, so one more request makes everyone
late. Or the chosen replica has died, and another one could have answered. Today
the gateway accepts everything in the first case and returns an error in the
second.

**Proposed gate for v0.5.** No improvement is required.

1. Overload is bounded. No replica ever holds more requests than its limit. A
   request that does not fit gets a `429` with `Retry-After` at once and
   reserves nothing.
2. A dead replica costs only the streams it had already started. While another
   replica is up and has room, no request fails because its connection was
   refused. Every attempt is released and recorded exactly once, and a stream
   that has started is never retried.
3. On two GPUs, `cost-aware` with the limit is compared with `cost-aware`
   without it, below capacity (P2 at 13 req/s) and at or above it (P2 at 20, P4 at 6),
   with the same prompts and arrival times. Predictions are committed before the
   runs. Report goodput, the share rejected, and latency of what was accepted,
   always together.
4. Earlier checks still pass in every run: the ledger is back to zero, predicted
   and counted cache share are within 5 points per replica, and gateway CPU stays
   below 70% of one core.

Conditions 1 and 2 need no GPU. If the cluster is out of reach, close them, leave
3 open and do not tag v0.5. Mock numbers do not stand in for condition 3.

**Dashboards are Week 6.** The roadmap puts Prometheus and Compose there. This
week produces the counters they will show; see
[what Week 6 gets](#what-week-6s-dashboard-gets-from-this-week).

## What I checked, and what it changes

Sources: the code on `main` (`8e480db`), the committed evidence, the vLLM 0.34.0
source from PyPI, and throwaway scripts against two mock workers. The scripts are
not committed.

| Assumption | What I found | Effect on the plan |
| --- | --- | --- |
| Overload only makes things slower | Worse than that. In the Week 4 pilot, P2 at 20 req/s served 15.1 req/s and **goodput was 0.0**: not one request met the SLOs | Goodput is the metric this week, not throughput |
| Bounded overload needs a queue in the gateway | A shared queue loses the cache. Whichever replica frees a slot takes the next request, so P2's hits fall from 91% to 62% (SIMULATED, table below) | No gateway queue. vLLM's own waiting line, kept short by the limit, is the queue |
| When the chosen replica is full, use the other one | That also costs hits (91% to 81%), because the other replica has to compute the prefix. But never using it is worse when all traffic shares one prefix: 40% rejected with a replica idle | Spill only to a replica that is nearly idle, otherwise reject (W5-3) |
| vLLM accepts everything | vLLM 0.34.0 has `--max-num-queued-reqs`. It answers `503` before the stream starts, "so the client can retry on another instance". Off by default | The gateway keeps its own limit, because only it knows both replicas and their caches. It must still treat vLLM's `503` as "try another" (W5-2) |
| A dead replica affects half the requests | Only under round robin. Its in-flight count stays at 0, so least-request keeps choosing it: 27 of 30 requests failed before exclusion, against 15 of 30 for round robin (two mocks, 10 req/s). Cost-aware: 26 of 30. Week 2 saw the same on GPUs: 12 responses with `502` in 3.3 s | Take a worker out on its first refused connection (W5-1) |
| Any `ConnectError` means the worker is gone | httpx raises the same class when the **gateway** runs out of file descriptors. The cause differs: `ConnectionRefusedError` against `OSError` 24 | Mark down only when the cause is a refusal. Otherwise one local fault takes every worker out |
| Retries are safe until the first byte (ADR 0002, 0003) | Too generous. The gateway relays the status line as soon as vLLM sends it, which is before prefill, and `test_status_line_is_sent_before_the_first_token` requires that | The limit for retries is the **status line**. Correct both ADRs |
| So retries miss requests that are still in prefill | True, but few. In Week 4's cost-aware runs on P2, requests spent 7% of their time waiting for the first token after the warm-up. Under least-request, which was overloaded, it was 60–69% | Keep the early status line. The limit keeps that share small |
| `summarize.py` can read these runs | It fails any run with `completed < num_prompts` or a gateway outcome other than `ok` | A planned run may declare that rejections are allowed (W5-5) |
| `vllm bench serve` can tell a rejection from a failure | Yes. It stores the reason phrase of any non-200 in `errors`, does not retry, and counts goodput only over successes | Count `Too Many Requests` there and compare it with the gateway's own count |
| `errors` is safe to publish | Not always. For a broken connection it holds a full Python traceback, with cluster paths. The sanitizer keeps the key | Reduce each entry to its last line (W5-5) |

**One prototype result.** With a mark-down on refusal and one retry, the 15, 27
and 26 responses with `502` above became **0** under all three policies. The five
streams already running on the killed mock were still cut, as they should be:
three mid-stream and two in prefill.

### Why a limit of 18

This is arithmetic from measured rates, not a measurement. A replica runs 16
sequences. A request that arrives when `k` others are waiting starts after about
`k` slots free up, then has to be prefilled. To meet the TTFT SLO of 1,000 ms:

```text
P2  10 req/s per replica (20.0 measured on two) → a slot frees every 100 ms
    full miss: 3,264 × 0.0726 = 237 ms          → k ≤ (1000 − 237) / 100 ≈ 7 → limit 23
P4  2.45 req/s per replica (4.9 measured on two) → a slot frees every 410 ms
    average prompt: 2,048 × 0.0726 = 149 ms      → k ≤ (1000 − 149) / 410 ≈ 2 → limit 18
```

The right number depends on the work per request, so one count has to follow the
slowest workload: **18**. The simulator agrees. P2 is nearly flat from 18 to 24,
while P4 falls apart above 18.

A cap on reserved prefill tokens, which Week 4's ledger would allow, looked better
in theory. In simulation no single value fitted both workloads: 20,000 tokens
suits P2, but on P4 at 5 req/s 14,000 rejects 47% and 28,000 still rejects 20%, for
no more goodput than the count, which rejects 11%.

### Preliminary sweep (Dec 23, SIMULATED)

A throwaway copy of `cache_sim.simulate` with a limit added: real router,
`cost-aware`, α = 0.1, 0.07256 ms per uncached token, five seeds, SLOs of 1,000 ms
TTFT and 40 ms TPOT. P2 and P3 at 20 req/s have 2,400 requests, P2 at 13 has
1,560, P4 has 900. These are **not** the registered predictions; W5-4 makes those.

Goodput in req/s (share rejected):

| Rule when the chosen replica is full | P2 at 13 | P2 at 20 | P3 at 20 | P4 at 6 | One shared prefix at 20 |
| --- | ---: | ---: | ---: | ---: | ---: |
| No limit (today) | 11.57 (0%) | 12.70 (0%) | 13.32 (0%) | 0.31 (0%) | 19.84 (0%) |
| Limit 16, shared queue in the gateway, up to 1 s | 10.68 (4%) | 3.24 (37%) | 13.37 (11%) | 3.33 (20%) | 19.84 (0%) |
| Limit 18, always use the other replica | 11.75 (3%) | 14.60 (20%) | 17.42 (10%) | 3.71 (21%) | 19.51 (2%) |
| Limit 18, always reject | 12.09 (3%) | 17.35 (10%) | 17.82 (9%) | 3.93 (21%) | **11.88 (40%)** |
| **Limit 18, spill below 8, else reject** | 12.10 (3%) | 17.41 (10%) | 18.15 (7%) | 3.93 (21%) | 19.51 (2%) |
| Limit 16, spill below 8 | 12.00 (4%) | 16.63 (13%) | 17.33 (12%) | 4.22 (26%) | 18.97 (4%) |
| Limit 20, spill below 8 | 12.06 (2%) | 17.72 (7%) | 18.33 (6%) | 2.00 (20%) | 19.75 (0%) |
| Limit 24, spill below 8 | 11.93 (1%) | 17.75 (5%) | 18.37 (4%) | 0.51 (19%) | 19.83 (0%) |

- **The choice of rule matters more than the number.** On P2 at 20, the rule moves
  goodput between 3.2 and 17.4. The limit moves it between 16.6 and 17.8.
- **Spilling below 8 is a safety valve.** On P2–P4 it changes little. It exists for
  the last column, where always rejecting wastes a replica.
- **Do not expect the size of these gains on GPUs.** The simulator was far too
  pessimistic about P4 without a limit in Week 4 (p95 16.9 s against 4.2 s
  measured). Expect the direction to hold and the gain to shrink.
- **Below capacity the limit still rejects 2–3%** on P2, during the cold start.
  After the first 30 s, goodput is the same with and without it (13.1 req/s).

## Order

| ID | What | Needs | Where |
| --- | --- | --- | --- |
| W5-0 | Buffer: Week 4's corrections, open PRs, repo to Week 5 | – | local, GitHub |
| PRE-2 | Is the cluster reachable? | – | cluster login |
| W5-1 | Take a worker out on a refused connection | W5-0 | local |
| W5-2 | One retry on another worker, before the status line | W5-1 | local |
| W5-3 | Admission limit, `429`, ADR 0009 | W5-2 | local |
| W5-4 | Limits in the simulator, predictions | W5-3 | local |
| W5-5 | Week 5 job; rejections in `summarize.py` and `sanitize.py` | W5-3 | local |
| GPU-7 | Bring-up and failure drills | W5-5, PRE-2 | cluster, 2 GPUs |
| GPU-8 | Limit on and off, Report 05 | GPU-7, W5-4 | cluster, 2 GPUs |

W5-4 and W5-5 touch different files and can run in parallel. W5-2 comes before
W5-3 because both change `pick()`, and a retry has to obey the limit. GPU-6 is
taken by the cache-event plan in PR #18.

**If time runs short, cut in this order:** P3 in GPU-8, the 5xx rule in W5-1, the
second drill, then P2 at 13 req/s down to one round. **Never cut:** the lifecycle
tests with two attempts, the check that a started stream is not retried,
predictions before the runs, and reporting rejections next to every latency
number.

---

## W5-0: Buffer, and set the repo to Week 5

- [ ] Finish F1–F4 of the [Week 4 review](week4-results-review.md), about 3
      hours. They are free to do on December 23–27, since the Week 4 runs are done.
      F1's `--warmup-seconds` is used again this week.
- [ ] Decide what happens to PRs #18 and #19 **before** W5-1. Both change
      `router.py`, `proxy.py` and `__main__.py`, as this week does. #18 is small and
      keeps default routing. Merging it first is the cheaper order.
- [ ] `CLAUDE.md`: current week and gate. Replace "No retries once bytes are sent"
      with the status-line rule (W5-2), and add an admission invariant (W5-3).
- [ ] `README.md`: Week 5 checklist that links this plan.

**Verify:** `make test`, `make lint`, `make smoke` pass on `main` before any Week 5
code. They did on December 23 (311 tests).

## PRE-2: Is the cluster reachable?

PR #18's plan says that a Duke security change on December 21 may block access
from off campus. I could not check that from here.

- [ ] Log in, submit a one-minute CPU job, and see that two GPUs can be requested.
- [ ] If not, tell Research Computing on Monday, not on Saturday. W5-1 to W5-5 do
      not wait for it.
- [ ] Decide who gets the first GPU session: GPU-6 (cache events) or GPU-7 and
      GPU-8. This plan assumes Week 5 goes first.

## W5-1: Take a worker out on a refused connection

**Idea.** A refused connection means that nothing is listening. Waiting for two
failed probes only gives a least-loaded policy 3 seconds to keep choosing it.

**Changes.**

- `Registry.record_refused(worker_id)`: an `up` worker goes `down` at once, with
  reason `refused`. It counts as a health transition, so the prefix index forgets
  that worker's cache, which is right after a crash. One good probe brings it back,
  as now.
- `Registry.record_failure(worker_id)`: three failed requests in a row (reset
  before headers, or a 5xx other than `503`) with no success between them also take
  the worker out, but never the last one that is up. This is for a worker that
  answers errors quickly, such as vLLM between its engine dying and its server
  exiting: least-request would keep choosing it. It comes back at the next good
  probe, so it fails a few requests per probe round instead of all of them.
- The proxy decides which one applies by walking the exception's causes to
  `ConnectionRefusedError`.

- [ ] **Unit (registry):** a refusal takes the worker down with one transition, and
      a second one adds nothing. A success resets the failure count. A 4xx or `503`
      never counts. The last worker up stays up under the 5xx rule.
- [ ] **Unit (proxy):** a `ConnectError` caused by `OSError` 24 changes no worker's
      health.
- [ ] **E2E:** kill one of two mocks under each policy. Only requests that were
      already connecting at the first refusal meet the dead worker (one in the
      prototype, against 15 to 27 today).

**Read closely:** the cause check. If it is wrong, a gateway that runs out of file
descriptors reports that every replica died.

## W5-2: One retry, before the status line

**Rule.** If an attempt fails before the gateway has sent the client a status line,
and another worker is available, try once more there.

| What happened | Retry? | Why |
| --- | --- | --- |
| Connection failed | yes | The worker never saw the request |
| Reset before the worker's headers | yes | The client has seen nothing. At worst some prefill is wasted |
| `503` from the worker | yes | vLLM sends it when its own queue is full, before starting |
| Any other status, `500` included | no | Relay it: the request itself may be the cause. vLLM also answers `500` when its engine has died, and W5-1's rule of three takes that worker out |
| Idle timer or request cap | no | The client has already waited; a second try would double that |
| Anything after the status line | **never** | Truncate, as today |

**Changes.**

- `proxy.py`: `_serve` runs up to two attempts inside **one** request cap and one
  disconnect watcher. Each attempt picks, reserves, relays and releases. The
  released attempt is recorded on its own worker, so A counts `ok` and B counts
  `upstream_error` for the same request.
- `Picker.pick(scope, body, exclude=frozenset())`. The excluded worker is not a
  candidate. Still no `await`, reservation still last.
- If there is no second worker, the client gets the first error unchanged: the
  worker's own `503` body, or today's `502`.
- Log fields `attempts` and `first_worker`. One log line per request, as now.
  `X-Worker-ID` names the worker that answered.
- `--retries N` (0 or 1, default 1). `0` is today's behavior. `--upstream` has one
  worker, so it never retries.
- ADR 0002 and 0003: "before the first byte" becomes "before the status line".

Choices I made, so you can overrule them:

| Choice | Why | Alternative |
| --- | --- | --- |
| Keep sending the status line before the first token | A client knows early that it is connected, and a test pins it. It costs about 7% of the requests in flight on a replica that dies | Hold it until the first token. Covers prefill too, but a request that crashes the engine would then be sent to the second replica as well |
| One retry | Two replicas, so there is one other place to go | A retry budget, needed with more replicas |
| Retry on by default | It only replaces an error the client would have seen | Off, and turned on per run |

- [ ] **Unit (`test_proxy.py`):** extend `test_request_lifecycle` with two
      attempts: refused then `ok`, `503` then `ok`, both refused, and a client that
      leaves during the second attempt. In every case both workers end with 0 in
      flight and 0 reserved work, each with exactly one outcome, and `stream_end`
      runs once.
- [ ] **Unit:** a worker that sends headers and then dies is not retried. The
      upstream sees one request.
- [ ] **Unit:** both attempts together end at one request cap, not two.
- [ ] **E2E:** kill a mock at 10 req/s. No `502` from refused connections, and only
      streams that had started are cut. Compare with the 15, 27 and 26 above.
- [ ] **Live (`verify`):** update `upstream-failures.md` and `health.md`.

**Read closely:** the attempt loop. The `slot_held` flag and `_finish` assume one
reservation per request today.

## W5-3: Admission limit

```text
chosen = policy(all workers that are up)          the policies do not change
chosen has room (in flight < max_in_flight)    →  use it
else the least busy worker is below spill_below →  use that one, reason "spill"
else                                           →  429, reserve nothing
```

**Changes.**

- `gateway/admission.py`: `Limits(max_in_flight, spill_below)` and one pure
  function over the candidates. It checks that `spill_below ≤ max_in_flight`.
- `router.py`: `pick()` calls it between the policy and `index.record`. Policies
  stay pure and know nothing about limits. If every worker is full, `pick()` says so
  before it parses the prompt, so a rejection is cheapest when it is needed most.
- `pick()` returns a `Rejected` value next to `Selection` and `None`. `None` still
  means that no worker is up.
- `proxy.py`: `Outcome.REJECTED`, status `429`, `Retry-After: 1`. A slot frees every
  100–410 ms per replica, so one second is enough. A rejected retry also gets `429`:
  the replica that is left has no room, and that is the real reason.
- `/debug/workers`: a top-level `admission` with the two settings and the number
  rejected. `Reason.SPILL` joins the route reasons.
- `--max-in-flight N` (default 0, no limit) and `--spill-below N` (default half the
  limit, at most 8). Week 4's commands keep their behavior.
- `/readyz` stays `200` when every worker is full. Full is not broken, and a health
  check must not take the gateway away because it is busy.
- `docs/decisions/0009-admission-control.md`: why no queue, why spill, why a count
  and not tokens, and why `429`. (0008 belongs to PR #19.)

Choices I made, so you can overrule them:

| Choice | Why | Alternative |
| --- | --- | --- |
| Limit on requests in flight | Exact, already kept, and it matches vLLM's 16 slots | Reserved prefill tokens: no value fitted both P2 and P4 |
| `429` for full, `503` for no worker | Client and logs can tell "slow down" from "broken" | `503` for both, as vLLM does |
| Same limit for every worker | Our replicas are identical | `ID=URL,limit`, needed for unequal replicas such as Week 2's H2 |
| Off by default | Earlier results stay reproducible | On, with 18 |

- [ ] **Unit (pure function):** room, spill, reject. One below the limit is
      admitted and at the limit it is not. The spill target must be below
      `spill_below`. A down worker is never a spill target.
- [ ] **Unit (router):** a rejection changes nothing: no in-flight count, no ledger,
      no index entry, no turn in the rotation. A policy that raises still leaves
      nothing reserved.
- [ ] **Unit (proxy):** the client gets `429` with `Retry-After` and the request
      ID, `stream_end` runs once with `rejected`, and no worker records an outcome.
- [ ] **E2E:** 100 requests at once against two slow mocks with a limit of 4. The
      mocks never see more than 4 each, and accepted + rejected = 100.
- [ ] **E2E:** all traffic on one prefix uses both workers.
- [ ] **Live (`verify`):** new feature file `admission.md` with those drives and the
      0-reserved check. The harness needs an eighth process for a limited gateway.
- [ ] **Perf:** routing p99 stays under 1 ms with 32 KB prompts, and rejecting with
      every worker full takes under 0.1 ms.

**Read closely:** `pick()` from the policy to the reservation. The check and the
reservation must stay in one step without an `await`, or two requests can take the
last slot.

## W5-4: Simulator and predictions

- [ ] `cache_sim.simulate` takes the limits and goes through the real
      `gateway.admission`. It returns the share rejected and the goodput of requests
      sent after the warm-up. Without limits, its output does not change.
- [ ] F5 from the Week 4 review: calibrate the 16-slot model on P4's measured runs,
      because P4 without a limit is where the simulator was most wrong.
- [ ] Sweep limits {16, 18, 20, 24} and `spill_below` {0, 4, 8, 12} on P2 and P4.
      Freeze one pair. P3 is not used for the choice.
- [ ] **Commit the predictions** before GPU-8, labeled SIMULATED: goodput, share
      rejected and p95 TTFT of accepted requests, per cell.
- [ ] Freeze the measurement window in the same commit: goodput and latency for
      requests sent **after the first 30 s** are the primary result, and the full run
      is shown next to them. Week 4's review had to do this after the fact.

**Hypotheses to register with the numbers:**

| Condition | Expected |
| --- | --- |
| P2 at 13, below capacity | No difference after the warm-up. A few rejections in the cold start only |
| P2 at 20, about capacity | Higher goodput with the limit, and p95 TTFT of accepted requests under 1 s. Total throughput slightly **lower**, since some requests are turned away |
| P4 at 6, above capacity | The largest gain. Without a limit almost nothing meets the SLO; with it about 4 of 5 requests are accepted and most of them do |
| P3 at 20 (held out) | Same direction as P2, smaller |
| Cache hits | Within 1 point of the run without a limit. A larger drop means the spill rule fires too often |

## W5-5: The Week 5 job

`deploy/slurm/week5-admission.sbatch`, built from `week4-cost.sbatch`. It reuses
`w4_gateway`, `reset_caches` and `routed_bench`, so `w4_gateway` moves to
`common.sh`.

**What changes from Week 4.**

- `LIMITS="off on"` replaces `POLICIES`, and the order alternates each round. The
  policy is `cost-aware` at α = 0.1, as frozen in Week 4. Run names become
  `W_LIMIT_rateR_rN`.
- The number of requests follows the rate, for a fixed duration: 120 s for P2 and
  P3, and 150 s for P4. Do not run P4 longer without a limit. The backlog grows by
  about one request per second, so after 270 s requests would wait 60 s for their
  first token and hit the idle timer.
- The manifest also records the limit, `spill_below`, retries and the warm-up
  window.

**`summarize.py` and `sanitize.py`.**

- `expected-results.csv` gets a column `allow_rejected`. For those runs, completed +
  rejected must equal the plan. Any other failure still rejects the run.
- New columns: requests rejected as the client saw them and as the gateway counted
  them (a mismatch fails the run), peak in flight per replica (above the limit fails
  the run), spills, and goodput after the warm-up.
- `sanitize.py` keeps only the last line of each entry in `errors`.

- [ ] **Unit:** fixtures with rejections allowed, not allowed, and miscounted. Week
      4's committed evidence gives the same `summary.csv` as before.
- [ ] **Unit (sanitize):** an `errors` entry with a traceback and a path comes out
      as one line without the path.
- [ ] **Live:** the job runs end to end with stubbed GPU tools and two mocks, as in
      Week 3. (Week 4 relied on the GPU pilot instead.)

## GPU-7: Bring-up and failure drills (about 40 minutes)

```bash
BRINGUP_ONLY=1 GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week5-admission.sbatch w5-bringup
DRILLS_ONLY=1 GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week5-admission.sbatch w5-drills
```

- [ ] **Bring-up:** separate GPUs and 192,000 cache tokens each, as in Week 4. Send
      40 requests at once with a limit of 18. vLLM's running + waiting never exceeds
      18 on either replica, and 4 or more get `429`.
- [ ] **Drill 1, Week 2's kill again:** least-request, 4 req/s, no limit, `SIGKILL`
      replica-b after 20 s. Week 2 had 12 responses with `502` and 3 cut streams.
      Expect 0 and about 3.
- [ ] **Drill 2, a kill under load:** P2 at 13 req/s, `cost-aware`, limit 18. One
      replica can serve about 10 req/s. Expect `429` for what does not fit, and p95
      TTFT under 1 s for what the survivor accepts once its cache has filled.
- [ ] After each drill: 0 in flight, 0 reserved work, replica-b back after one good
      probe.

## GPU-8: Limit on and off, and Report 05

| Stage | Runs | Purpose |
| --- | ---: | --- |
| P2 at 13 and 20 req/s | 2 rates × on/off × 3 rounds = 12 | Does it cost anything below capacity, and help above it? |
| P4 at 6 req/s | on/off × 3 rounds = 6 | Large requests, no cache |
| P3 at 20 req/s (held out) | on/off × 3 rounds = 6 | Does the frozen limit carry over? |

24 runs. Week 4 took 3.2 minutes per run of this length, so about 1.5 hours with
bring-up. Submit P2 first as its own job. A failure then costs at most half.

- [ ] Every run: caches reset, ledger 0 before and after, no health transitions, no
      retries, CPU samples, client and gateway rejections equal.
- [ ] Sanitize and commit the evidence. Read every remaining `errors` entry first.
- [ ] `docs/reports/05-admission-control.md`: question, the rule and why 18,
      predictions, setup, results per round with paired differences, drills, negative
      results, limits, reproduction.
- [ ] Figures: goodput by offered rate with and without the limit; accepted, late
      and rejected requests as shares of what was sent; the kill timeline.

**How to read the result.** Rejecting work always improves the latency of what is
left. So never show a TTFT without the share rejected beside it, and compare the two
arms on goodput **over all requests sent**, where a rejection counts as a miss.

---

## Day by day

| Day | Hours | Work |
| --- | ---: | --- |
| Mon Dec 28 | 3 | PRE-2. W5-0: what is left of F1–F4, the open PRs, repo to Week 5. Work the "limit of 18" arithmetic yourself before reading code |
| Tue Dec 29 | 3 | Study overload and retries. W5-1 with its tests. Start W5-2 |
| Wed Dec 30 | 3 | W5-2: attempt loop and lifecycle tests, then the kill test |
| Thu Dec 31 | 3 | W5-3: admission, ADR 0009, `verify` feature |
| Fri Jan 1 | 0 | Off |
| Sat Jan 2 | 4 | W5-4: freeze the limit, commit predictions. W5-5 and its dry run. Submit GPU-7, then GPU-8 |
| Sun Jan 3 | 2 | Sanitize, summarize, Report 05, README gate |

This is tight if F1–F4 are still open on Monday. If GPU-8 slips past Sunday, finish
it beside Week 6, whose Compose and Prometheus work needs no GPU. Do not skip the
predictions to catch up.

## What to study

| Topic | Why it matters this week | Time |
| --- | --- | --- |
| Google SRE book, "Handling Overload" and "Addressing Cascading Failures" | Why serving fewer requests can serve more users, and how retries turn a small failure into a large one | 60 min |
| Little's law as a concurrency limit | L = λW turned around: fix L, and the wait is bounded whatever the arrival rate | 30 min |
| Envoy docs: outlier detection and circuit breaking | The production version of W5-1 and W5-3. Compare its 5xx rule and its maximum ejection share with ours | 30 min |
| vLLM's `max_num_queued_reqs` and `max_num_queued_tokens` (`vllm/config/scheduler.py`) | The same idea inside the engine, and why its token count overestimates | 20 min |
| "The Tail at Scale" (Dean and Barroso, 2013) | Hedged requests: the other use of a second replica, and why it is a poor fit when each request costs GPU time | 40 min |

By Sunday you should be able to explain without notes: why throughput can stay high
while goodput is zero; why least-request makes a dead replica worse; why a shared
queue and a prefix cache work against each other; and why a retry is safe before the
status line but not after it.

## What Week 6's dashboard gets from this week

Week 6 exports metrics and draws them. This week only makes sure that the numbers
exist, in the request log or in `/debug/workers`, so that nothing in the request path
has to change for a panel.

| Panel | Source | New this week? |
| --- | --- | --- |
| Requests by outcome, rejected included | `outcome` | `rejected` |
| Requests in flight against the limit, per replica | `in_flight`, `admission.max_in_flight` | the limit |
| Retries, and which worker caused them | `attempts`, `first_worker` | yes |
| Replica health and why it changed | `health`, `transitions`, log reason `refused` | the reason |
| Route reasons | `route_reason` | `spill` |
| Time to first byte | `ttfb_ms` | no; Week 6 adds the histogram |

## Not this week

- `/metrics` on the gateway, Prometheus, Grafana, Compose (Week 6).
- A queue in the gateway, per-tenant limits or priorities. The sweep argues against
  the first, and nothing here sends the other two.
- Limits that adapt to measured latency. Two workloads with one fixed limit come
  first.
- A replica that hangs instead of dying. Frozen with `SIGSTOP`, a mock was excluded
  after 5.0 s, but requests already sent to it waited for the idle timer (60 s by
  default). Moving them when the worker goes down is the natural next step. **Stretch
  goal**, only for requests without a status line.
- Hedged requests, and retries after the status line.
- Retuning α or the load gap. Both stay frozen, so a difference comes from the limit.
