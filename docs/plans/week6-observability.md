# Week 6 plan: an observable, reproducible deployment (v0.6)

Written December 23, 2026, revised after an outside review, and **built the same day,
before Week 5**, because the cluster's GPUs are unreachable. [What was built, and what
changed](#what-was-built) is the current state. The rest is the plan as it was, with its
boxes ticked. No GPU is needed for the gate.

**Question.** When something goes wrong, can you tell what, where and why from one
page, without reading logs? And when the gateway sends a request to one replica and
not the other, can you see the reason, and whether it paid off? Until now every answer
came after the run, from `summarize.py`.

**Proposed gate for v0.6.**

1. **Reproducible.** From a clean clone, one command starts two mock replicas, the
   gateway, a load generator, Prometheus and Grafana. The dashboard is there without
   a click, and a script confirms that every panel returns data within 2 minutes.
2. **True.** After a run, the gateway's `/metrics` agrees exactly with its request
   log and with `/debug/workers`. Every request is counted once, whatever its outcome,
   and a retried one is one request with two attempts.
3. **Harmless.** Answering a scrape holds the event loop for less than 1 ms with two
   workers. With 64 live streams, loop delay, routing p99 and CPU do not change
   measurably when the gateway is scraped.
4. **Useful.** Each of six faults shows the picture this plan predicts, and the page is
   back to normal within 3 minutes of the repair. Then a script draws five cases at
   random, repeats allowed, with "nothing wrong" among them. You name all five from the
   dashboard alone, within 2 minutes each.

Recording a real GPU run (GPU-9) is wanted but is **not** part of the gate, because
cluster access is uncertain. Without it, call the dashboard "tested on mock workers,
with queries checked against a real vLLM scrape", and nothing stronger.

## What was built

| Gate | State | Evidence |
| --- | --- | --- |
| 1 Reproducible | ✅ | `make observe` from nothing: 8 s to a running stack, all 49 queries with data within 10 s. CI does the same on every pull request |
| 2 True | ✅ | About 200 mixed requests in `tests/e2e/test_metrics_e2e.py`: `/metrics`, the request log and `/debug/workers` agree exactly. On the live stack the client's own count agreed too. The retry half waits for Week 5 |
| 3 Harmless | ✅ | 0.10 ms per scrape. No effect on loop delay, `pick()` or CPU beside 64 streams ([0010](../decisions/0010-metrics.md)) |
| 4 Useful | half | `drill.py check`: all six faults show the expected picture and heal in time. **The five blind draws are yours to do**: `drill.py blind` |

**Added with Week 5 (December 30):** `rejected`, `spill` and `retry`,
`adaptiveserve_worker_limit` and `adaptiveserve_retries_total`, the limit's line in panel 4,
`rejected` as a band of its own in panel 1, and a seventh drill, overload with a limit. Two
things differ from the design below. Panel 11 shows retries as requests per second by the
replica that failed, not as a share, because a share needs a second axis. "Policy, limit"
is one text, from the labels of `adaptiveserve_info`.

**What changed on the way, and why:**

| Planned | Built | Why |
| --- | --- | --- |
| The dashboard is JSON, edited in the browser and exported | Written in Python (`deploy/compose/grafana/dashboard.py`), which generates the JSON | 2,700 lines of Grafana JSON cannot be reviewed. A test fails if the two differ |
| The wrong cache map: `POST /reset_prefix_cache` | A replica with a sixth of the cache the gateway was told about | The reset is refused while requests run, and a reset cache refills in seconds |
| Pin Grafana by digest | Also `GF_PLUGINS_PREINSTALL_DISABLED` | At every start, Grafana replaces its bundled plugins with newer ones from the internet |
| Top-line tiles show the last value | They ask for the value now | The last point of a range is still there after its data stopped, so a dead gateway would have shown its last good number |
| Red for failed, orange for late | Crimson and amber | A color check failed the first pair even for full color vision |
| Panel 13 | Two: 13a answers, 13b takes how long | Two units do not share an axis |
| A slow replica: 5 times the token delay | 3 times, with less traffic | At 5 times its slots fill up within a minute, and it looks like an overload |
| Replay of Week 4 only if there is no GPU | Built: `make observe-replay` | It is the only real GPU data the page can show today |

**Two gateway bugs the work brought to light.** Both are older than Week 6:

- *A 502 for no reason.* The dashboard showed a few `upstream_error` on a healthy stack. The
  gateway kept idle connections for 90 s, but uvicorn, which serves vLLM, closes them after
  5 s. A request sent at that moment failed: 42 of 1,200 when connections were reused after
  5.0 s of idleness, none after 4.5 or 5.5 s. The gateway now drops them after 4 s
  (`_KEEPALIVE_EXPIRY`), and 3,600 requests at the same timings all succeeded. The GPU runs
  so far never hit it.
- *A bug in a policy read as "all replicas are down".* An exception in `pick()` was counted
  as `no_worker`. It is `internal_error` now, and shows in "Bugs seen". The client still
  gets a 503.

**What the review caught** that the tests had passed: the drill that cuts metrics also cut
traffic (the gateway shared its network), one annotation could never appear (its value was
0), "slow replica" turned into an overload within a minute, and an interrupted drill left the
stack broken. Each now has a test or a stricter drill sign.

**Not verified:** nothing has run on the cluster. `start_prometheus` was tested in a Linux
container with fake targets. The CI job has not run on GitHub yet.

## What I checked, and what it changes

Sources: the code on `main` (`8e480db`), the committed evidence, the
[Week 5 plan](https://github.com/yuancx2025/AdaptiveServe/pull/20) (still a draft),
and throwaway scripts that are not committed. When this was written, nothing had been
tried in Prometheus or Grafana. That was the largest risk, and the reason W6-1 takes one
metric through the whole chain before anything else is built.

| Assumption | What I found | Effect on the plan |
| --- | --- | --- |
| Throughput tells you if the system is healthy | It hides overload. In Week 4's first P2 round, all four policies completed 12.4–12.9 req/s. The share answered within 1 s was 22%, 1%, 88% and 89% | The first panel shows what happened to each request, not how many there were |
| vLLM's metrics cover outcomes | They miss cancellations. In Week 2's drill a cancelled stream raised vLLM's first-token count from 6 to 7, but no completion or abort counter moved | Outcomes come from the gateway |
| Latency panels show trouble as it happens | They lag, because a request is counted when it ends. In Week 4's least-request run the first request passed 1 s without a token at 2.1 s, and the first late one finished at 5.8 s. If a replica hangs, the gap is the 60 s idle timer | A live count of overdue requests |
| Route reasons say why a replica was chosen | Not on a retry. With the failed replica excluded, one is left, and both cache policies call that forced choice `affinity` | A `retry` reason |
| `no_match` means no replica has the prefix | It also covers prompts the index cannot read, which is every chat request | Count those separately. Week 7 sends chat |
| We will see a hot replica in our workloads | Never so far. In all 26 prefix-aware and cost-aware runs of Week 4, neither replica got more than 57% of the requests. One hot prefix is not enough either: at 13 req/s it is soon cached on both replicas and splits 50/50 (SIMULATED) | A drill that turns the load term off, or panel 7 is never tested |
| Percentiles of vLLM's queue time show queueing | Its first bucket ends at 300 ms, and about 73% of Week 4's requests fell in it | Use means (`_sum / _count`), which are exact |
| Time per output token shows a slow stream | Only after it ends, and never for a cancelled one. Inter-token latency counts every token as it is sent (72 to 193 in the cancellation drill). In Week 4 their means were equal, 23.7 ms | Chart inter-token latency: the mean and p99 |
| Any histogram gives a usable p95 | On Week 4's TTFTs, vLLM's own buckets overstate p95 by up to 46%. The buckets proposed below stay within 16% | Our own buckets for time to first byte |
| The dashboard can compare policies | No. After the warm-up on P1, least-request had a p95 of 86 ms and cost-aware 95 ms. The histogram says 98 and 99 | The dashboard finds trouble. Reports compare policies |
| Goodput can be charted live | Our goodput needs both SLOs on the **same** request. Two separate histograms cannot say that | Chart "in time" (first token within 1 s, answered in full), and never call it goodput |
| KV-cache usage, GPU utilization and routing time belong on the page | KV usage never passed 28%, with 0 preemptions in 21 scrapes. `nvidia-smi` reported 100% before vLLM had loaded. Routing p99 has its own test, and stayed under 1 ms on the test machine | Left out. Two flat lines and one misleading one |
| `/metrics` might slow the streams | With 64 streams, 3,000 chunks/s and 10 scrapes/s, p99 loop delay was 1.5 ms, against 1.7 ms without scraping: no measurable effect | No thread and no cache |
| The mock can feed the dashboard | It always reports 0 waiting, and has no queue, prefill or token-latency histograms | W6-3 gives it slots and those three histograms |
| Containers stop like our jobs do | Docker kills a container after 10 s. The gateway may drain for 30 s, then 5 more | `stop_grace_period: 40s`, or `docker compose down` cuts streams |
| Scraped data is safe to show | vLLM's `model_name` label is the full cluster path of the model | Drop that label at scrape time, before it reaches a screenshot |

## The dashboard

One page, read from top to bottom: **are clients fine, where do requests wait, why
does traffic go where it goes and does that pay off, can I trust what I see?** Every
panel answers one question. Replica-a and replica-b keep the same colors everywhere.

```text
┌ Within SLO ┬ Overdue now ┬ Not served ┬ Replicas up ┬ Bugs seen ┬ Policy, limit┐
├ CLIENTS ───┴─────────────┴─┬──────────┴─────────────┼───────────┴──────────────┤
│ 1 What happened to requests│ 2 Time to first token  │ 3 Not served, by reason  │
├ WAITING ───────────────────┼────────────────────────┼──────────────────────────┤
│ 4a replica-a: load         │ 4b replica-b: load     │ 5 Where first-token time │
│                            │                        │   goes                   │
│                            │                        │ 6 Time between tokens    │
├ ROUTING ───────────────────┴────────────────────────┴──────────────────────────┤
│ 7 Replicas side by side: traffic, cache hits, waiting, queue, first token, ... │
├────────────────────────────┬────────────────────────┬──────────────────────────┤
│ 8 Cache hits: predicted    │ 9 Why each replica     │ 10 First token by reason │
│   and counted              │   was chosen           │ 11 Attempts per replica  │
├ GATEWAY AND TELEMETRY ─────┼────────────────────────┼──────────────────────────┤
│ 12 CPU, share of one core  │ 13 Targets answering, and scrape time             │
└────────────────────────────┴───────────────────────────────────────────────────┘
```

### What each panel tracks

| # | Panel | Shows | Source | Trouble looks like |
| --- | --- | --- | --- | --- |
| – | Within SLO | Share of **all** requests answered in full with a first token within 1 s. Rejected and failed requests count as misses | gateway | Under 95% |
| – | Overdue now | Requests at a replica for more than 1 s without a first token | gateway | Above 0 for long. Rises before any latency panel does |
| – | Not served | Share rejected or failed | gateway | Above 1% |
| – | Replicas up | Up according to the gateway, and answering Prometheus | both | The two disagree, or fewer than 2 |
| – | Bugs seen | Internal errors plus ledger corrections | gateway | Anything but 0 |
| 1 | What happened to requests | Stacked req/s: in time, late, rejected, failed, cancelled | gateway | The total stays flat while "late" grows |
| 2 | Time to first token | p50, p95, p99 of answered requests, with a line at 1 s | gateway | p95 leaves p50 behind |
| 3 | Not served, by reason | Every outcome except `ok`, as counts, and streams cut mid-way | gateway | `upstream_error`: a replica. `no_worker`: all of them. `rejected`: the limit |
| 4 | Replica load | Requests the gateway has in flight and overdue, over vLLM's running and waiting, with lines at 16 slots and at the Week 5 limit | both | Waiting above 0 for long, or one replica full and the other idle |
| 5 | Where first-token time goes | Mean queue, prefill and everything else, stacked | both | Queue dominates: overload. Prefill: cache misses. The rest: gateway, network or tokenizer |
| 6 | Time between tokens | Mean and p99 per replica, with a line at 40 ms for the mean | vLLM | One replica slower than the other while panel 2 looks fine |
| 7 | Replicas side by side | One row per replica: share of traffic, cache hits, waiting, reserved work, mean queue time, first token, time between tokens | both | The replica with the most traffic has the best cache hits **and** the slowest first token |
| 8 | Cache hits | Per replica, the gateway's prediction and vLLM's count | both | A gap above 5 points: routing follows a wrong map |
| 9 | Why each replica was chosen | Share of `affinity`, `load`, `no_match`, `spill`, `retry`, and prompts the index could not read | gateway | No `load` at all: the policy never weighs load |
| 10 | First token by reason | Mean time to first token for each reason | gateway | `affinity` slower than `no_match`: the cache is not worth the wait |
| 11 | Attempts per replica | Attempts by worker and outcome, and the share that are retries | gateway | A failing replica that gets more traffic |
| 12 | CPU | Share of one core, with a line at 70% | gateway | Near 70%: the single event loop is the limit |
| 13 | Targets answering | Which targets answered Prometheus, and how long each took | Prometheus | A target is missing, or the gateway's time rises: its event loop is stalled |

**Panels 7, 9 and 10 are the point of the page.** Panel 9 says why the gateway chose,
panel 10 what the request got for it, and panel 7 what the choices add up to. Sending
requests to the cached prefix is only good until that replica is the slow one.

**Panel 10 does not prove cause.** Requests get the reason `load` exactly when the
system is busy, so they look slow for that reason too. It tells you where to look. An
experiment with paired runs, as in Week 4, tells you why.

**Missing is not zero.** An idle replica and one whose metrics have disappeared must
look different. Lines stop where data stops (Grafana's "connect null values" stays off),
stats read "No data", and no vLLM query ends in `or vector(0)`.

Three annotations mark the timeline: a replica changed health, a process restarted
(with the policy it started with, since a policy cannot change without a restart), and a
target stopped answering. The first two use counters, not the current state, because a
replica that goes down and comes back between two scrapes would otherwise leave no trace.

### Would it have shown what we already learned the hard way?

| What happened | How we found out | Panel |
| --- | --- | --- |
| Week 4 pilot, P2 at 20 req/s with cost-aware: 15.1 req/s served, goodput 0.0 | `summarize.py`, after the run | 1: most of it late (the median first token took 5.5 s) |
| Week 4: the full-run p95 mostly measured the cold start | A review the next day | 2: a spike in the first 30 s, then flat |
| Week 4: cost-aware never weighed load on P2 | The same review | 9: no `load` |
| Week 4: up to 40 requests waiting on one replica under least-request | Route samples | 4 and 5 |
| Week 2: a dead replica got 12 more requests in 3.3 s | The drill's own analysis | 11, and the health annotation |

I rebuilt Week 4's first P2 round this way from the committed evidence. Panels 1, 2 and
4 separate the policies at a glance. Panel 8 shows why: vLLM counted 60–63% cache hits
under round robin and least-request, and 88–89% under the other two. Panels 9 and 10
have nothing to split for the first two, because those policies never give a reason.

### Queries that are easy to get wrong

```promql
# 1. In time, and late. Bucket labels are "1.0", not "1": Prometheus 3 normalizes them.
sum(rate(adaptiveserve_ttfb_seconds_bucket{le="1.0"}[$__rate_interval]))
sum(rate(adaptiveserve_ttfb_seconds_count[$__rate_interval]))
  - sum(rate(adaptiveserve_ttfb_seconds_bucket{le="1.0"}[$__rate_interval]))

# Within SLO. Divide by all requests, not by the answered ones: if 20 of 100 are
# rejected and 80 are in time, this is 80%, not 100%. Requests that are the client's
# own doing are left out.
sum(rate(adaptiveserve_ttfb_seconds_bucket{le="1.0"}[$__rate_interval]))
  / sum(rate(adaptiveserve_requests_total{endpoint!="other",
      outcome!~"bad_request|upstream_4xx|client_cancelled|cancelled"}[$__rate_interval]))

# 2. Add up the buckets first, then take the quantile. Never average two p95s.
histogram_quantile(0.95, sum by (le) (rate(adaptiveserve_ttfb_seconds_bucket[$__rate_interval])))

# 5. Means can be subtracted from each other. Percentiles cannot.
sum(rate(vllm:request_queue_time_seconds_sum[$__rate_interval]))
  / sum(rate(vllm:request_queue_time_seconds_count[$__rate_interval]))

# 8. One is in bytes and the other in tokens, but a share has no unit. The fixed
# window is long because vLLM counts a prompt when it starts it, not when it is sent.
sum by (worker) (rate(adaptiveserve_matched_bytes_total[2m]))
  / sum by (worker) (rate(adaptiveserve_prompt_bytes_total[2m]))
sum by (worker) (rate(vllm:prefix_cache_hits_total[2m]))
  / sum by (worker) (rate(vllm:prefix_cache_queries_total[2m]))

# 11. Retries as a share of attempts. Attempts / requests would hide them during
# overload, because a rejected request is a request with no attempt.
sum(rate(adaptiveserve_retries_total[$__rate_interval]))
  / sum(rate(adaptiveserve_attempts_total[$__rate_interval]))
```

## What the gateway exports

Everything the registry and router already hold is **read when Prometheus asks**, so
no second copy can drift from the first. Only the metrics marked "new" keep state of
their own, updated in the proxy's hooks that ADR 0002 set aside for this.

| Metric | Type | Labels | From |
| --- | --- | --- | --- |
| `adaptiveserve_requests_total` | counter | `endpoint`, `outcome` | new |
| `adaptiveserve_streams_cut_total` | counter | `outcome` | new, `rs.truncated` |
| `adaptiveserve_ttfb_seconds` | histogram | `worker`, `reason` | new, only for `ok` completions and chat |
| `adaptiveserve_worker_overdue_requests` | gauge | `worker` | new, counted over the open requests at scrape time |
| `adaptiveserve_unreadable_prompts_total` | counter | – | new, `selection.prompt_bytes == 0` |
| `adaptiveserve_retries_total` | counter | `first_worker` | new, since W5-5 |
| `adaptiveserve_attempts_total` | counter | `worker`, `outcome` | `WorkerState.outcomes` |
| `adaptiveserve_worker_up` | gauge | `worker` | `WorkerState.health` |
| `adaptiveserve_worker_transitions_total` | counter | `worker` | `WorkerState.transitions` |
| `adaptiveserve_worker_in_flight` | gauge | `worker` | `WorkerState.in_flight` |
| `adaptiveserve_worker_reserved_tokens` | gauge | `worker`, `kind` | the work ledger |
| `adaptiveserve_worker_limit` | gauge, 0 without a limit | `worker` | `Router.max_in_flight`, since W5-5 |
| `adaptiveserve_prompt_bytes_total`, `adaptiveserve_matched_bytes_total` | counter | `worker` | `PrefixIndex` |
| `adaptiveserve_route_reasons_total` | counter | `worker`, `reason` | `Router._reasons` |
| `adaptiveserve_ledger_corrections_total` | counter | – | new, in `Registry.release` |
| `adaptiveserve_info` | gauge, always 1 | `policy`, `max_in_flight` | `Router` |
| `process_cpu_seconds_total`, `process_start_time_seconds` | – | – | `time.process_time()` |

- **Requests and attempts are different things.** From Week 5 on, a retried request is
  one request and two attempts. Counting only attempts would show an error that no
  client ever saw.
- **Overdue requests need a list of open ones.** `worker_picked` adds a request and
  `stream_end` removes it. Key it by `id(rs)`: `RequestState` cannot be put in a set, and
  the request ID can come from the client, so two open requests may share one.
- **Why count ledger corrections?** The registry repairs a leak as soon as the replica
  is idle, so the leak disappears from panel 7. The log line is the only sign today.
- **Every outcome and reason is exported from the start, at 0.** `rate()` cannot see the
  first event of a series that did not exist before it, so the first failure would be
  missed. A policy without reasons uses `reason="none"`.
- **Labels come from fixed lists.** `endpoint` is `completions`, `chat` or `other`,
  never the client's path: a client could invent a new path for every request, and each
  would be a new series. No request IDs, no prompt text, no block keys.
- **Time to first byte is the first token only for streams.** Without `stream: true` the
  first byte arrives with the whole answer, so such a request reads as late. All our
  benchmarks stream. The panel's description says so.
- **Buckets for `ttfb_seconds`:** 0.025, 0.05, 0.075, 0.1, 0.15, 0.2, 0.3, 0.5, 0.75,
  **1.0**, 1.5, 2, 3, 4, 6, 8, 12, 20, 60 seconds. The SLO is a bucket bound, so the share
  within it is counted, not interpolated.

Choices I made, so you can overrule them:

| Choice | Why | Alternative |
| --- | --- | --- |
| Hand-written `/metrics`, tested with `prometheus_client`'s parser | I built both on the same state, and their samples were identical. By hand: 0.08 ms per scrape with two workers, 0.23 with eight. Library: 0.85 and 3.0 ms. The library goes into the `dev` group, where it checks our format and never runs in the gateway | A `prometheus_client` collector in the gateway: less code to own, a third runtime package, and close to the 1 ms limit already |
| Time to first byte is recorded when the request ends | Then its count equals the count of `ok` requests, and panel 1's parts add up to the total. The overdue count covers what this delays | At the first byte: fresher, but a stream cut later would count as both answered and failed |
| The header shows policy and limit, not the workload | The gateway cannot know the workload. Recorded runs have it in `events.csv` | A label set by hand on every start, wrong as soon as someone forgets |
| One dashboard | Four rows are quicker to learn than four pages | One per audience |
| Same port as the API | No second server | A private port, once the gateway faces real users |
| No alerts | Nobody is on call for this project. The thresholds are drawn on the panels | Alertmanager |

## Order

| ID | What | Needs | Files |
| --- | --- | --- | --- |
| W6-0 | Buffer: finish Week 5, repo to Week 6 | – | `CLAUDE.md`, `README.md` |
| PRE-3 | Docker images, and is Prometheus allowed on the cluster? | – | – |
| W6-1 | One counter and one histogram through the whole chain, ADR 0010 | W6-0, PRE-3 | `gateway/`, `deploy/compose/`, `Dockerfile` |
| W6-2 | The other gateway metrics | W6-1 | `gateway/` |
| W6-3 | Slots and histograms in the mock | W6-1 | `mockworker/` |
| W6-4 | All panels, contract test, query tests | W6-2, W6-3 | `deploy/compose/grafana/`, `tests/` |
| W6-5 | Fault drills and runbook | W6-4 | `deploy/compose/`, `docs/runbook.md` |
| W6-6 | Prometheus inside Slurm jobs | W6-4 | `deploy/slurm/`, `benchmarks/sanitize.py` |
| GPU-9 | Record one real run (not in the gate) | W6-6 | cluster, 2 GPUs |

W6-2 and W6-3 touch different files and can run in parallel. Each row is one pull
request.

**If time runs short, cut in this order:** GPU-9, W6-6 (it can wait for the first GPU
job of Week 7), panel 10, then the drill for lost metrics. **Never cut:** W6-1 first, the
contract test, the exact match between metrics and log, and the blind draws.

---

## W6-0: Buffer, and set the repo to Week 6

- [ ] Finish what is left of Week 5. If GPU-8 slipped, it can run beside this week.
- [x] W5-1 to W5-3 are built. Without them the limit, `rejected`, `spill` and
      retries do not exist, and panels 1, 3, 4, 9 and 11 lose those series.
- [x] W5-2 gives a pick with an excluded worker the reason `retry`. If W5-2 landed
      without it, W6-2 adds it. `summarize.py` needs no change: it makes a column for
      each reason it finds.
- [x] Decide on PR #19 before W6-3. It rewrites much of `mockworker/`. (Decided: built from
      `main`. Whichever lands second has to merge `mockworker/server.py` by hand.)
- [x] `CLAUDE.md`: current week and gate, and a metrics invariant (W6-1 states it).
- [x] `README.md`: Week 6 checklist that links this plan.

**Verify:** `make test`, `make lint`, `make smoke` pass on `main` first.

## PRE-3: Images and cluster

- [x] Start Docker Desktop. Pull Prometheus (3.13 is the current long-term release) and
      Grafana 13, and pin both **by digest**, so that a rebuild in March gives the same
      stack.
- [x] Confirm the provisioning key for the data source's scrape interval (I expect
      `jsonData.timeInterval`). Grafana assumes 15 s, and does not read Prometheus's
      configuration. `$__rate_interval` is four times that value, so with 5 s scrapes the
      default makes every window three times too wide.
- [ ] On the cluster: may a job run the Prometheus binary from scratch storage?

## W6-1: One metric through the whole chain

**Idea.** Five programs have to agree before a single panel works. Find out where they
do not with two metrics, not with twenty.

```text
load ──► gateway:8080 ──► replica-a:8000, replica-b:8000
              ▲                  ▲
              └── prometheus ────┘ ◄── grafana:3000
```

**Gateway.**

- `gateway/metrics.py`: a counter, a histogram, `observe(rs)` for the `stream_end` hook,
  and `render()`, which builds the text. Only `adaptiveserve_requests_total` and
  `adaptiveserve_ttfb_seconds` for now.
- `__main__.py` passes `Hooks(stream_end=metrics.observe)`. `app.py` serves
  `GET /metrics`, with or without `--worker`. It never goes through the proxy, so a
  scrape reserves nothing.
- `docs/decisions/0010-metrics.md`: why hand-written, why read at scrape time, why
  requests and attempts are separate.
- **New invariant:** a metrics hook never raises and never awaits. `observe` runs in the
  proxy's `finally` block, so an exception there would lose the request's log line.

**Stack.**

- [x] One image for the gateway and the mocks, built with `uv sync --frozen --no-dev`.
      `.dockerignore` keeps out `runs/`, `.git`, `.venv` and `deploy/slurm/site.env`:
      `COPY . .` would otherwise put private files in an image layer.
- [x] Every port is published on `127.0.0.1` only. Grafana allows anonymous viewing.
- [x] `stop_grace_period: 40s` for the gateway, and its command in exec form, so that
      SIGTERM reaches Python and not a shell.
- [x] Prometheus reaches the mocks over a Docker network of its own, so a drill can cut
      their metrics without touching their traffic.
- [x] Prometheus scrapes every 5 s. Each vLLM target gets a static label
      `worker: replica-a`, equal to the gateway's worker ID. Without it no query can put
      both views of a replica side by side. `model_name` is dropped here.
- [x] Load generator: Poisson arrivals, shared prefixes, a rate you can change. Use
      `benchmarks/trace_client.py` if PR #19 is merged, else a small httpx script.
- [x] Two provisioned panels: 1 (without the outcomes that need W5) and 2.
- [x] `make observe` starts everything, `make observe-down` stops it.

**Verify:**

- [x] A fresh clone in an empty directory reaches a live dashboard with `make observe`
      alone. During `docker compose stop gateway`, a 20-second stream finishes.
- [x] After 200 requests, the counter in Prometheus equals the lines in the request log.
- [x] **Panel check** (`deploy/compose/check.py`, run in CI from now on). It sends every
      query in the dashboard to the live Prometheus and fails if one returns nothing.

**Read closely:** `observe`, and where the proxy calls it.

## W6-2: The other gateway metrics

- [x] The rest of the table above. `Registry` counts its own corrections, which it only
      logs today.
- [x] **Unit:** one test per outcome, through `test_request_lifecycle`: exactly one
      request counted, `ttfb_seconds_count` equals `requests_total{outcome="ok"}` over
      the completions and chat endpoints, and no request left in the open list.
- [x] **Unit:** the output goes through `prometheus_client`'s parser, with a worker ID
      that has a quote and a backslash. `parse_worker_id` allows both, and either would
      break the whole scrape if it were not escaped.
- [x] **Unit:** a path the client made up lands in `endpoint="other"`. Two open requests
      with the same `X-Request-ID` are counted as two.
- [x] **E2E:** a replica that accepts a request and stays silent shows as overdue after
      1 s, long before the request ends.
- [x] **E2E:** a refused first attempt and a good second one: one request, `ok`; two
      attempts, one per worker; one retry; one route with reason `retry`.
- [x] **E2E:** 200 mixed requests (ok, chat, cancelled, crashed, 4xx). `/metrics`, the
      request log and `/debug/workers` agree exactly.
- [x] **Live (`verify`):** new feature file `metrics.md`.
- [x] **Perf:** rendering stays under 1 ms at p99 with two workers (prototype: 0.09 ms).
      With 64 streams, compare loop delay, routing p99 and CPU with and without a scrape
      every second, in alternating windows of the same run, so that a busy laptop affects
      both sides. A change above 1 point of CPU fails.

## W6-3: Slots and histograms in the mock

- [x] `--max-running N` (default 0, unlimited, as now). Request N+1 waits, and
      `vllm:num_requests_waiting` finally moves.
- [x] `vllm:request_queue_time_seconds` and `vllm:request_prefill_time_seconds`, recorded
      when a request finishes and not when it is cancelled, as vLLM does.
- [x] `vllm:inter_token_latency_seconds`, recorded with every token, cancelled streams
      included, as vLLM does. All three use vLLM's bucket bounds and labels.
- [x] **Unit:** 20 requests at 16 slots: 16 running, 4 waiting. A cancelled waiter frees
      its place.

## W6-4: All panels and their tests

A dashboard fails silently: a renamed metric is an empty panel, not an error. The panel
check from W6-1 needs a running stack. Two more tests do not.

- [x] **Contract test** (`tests/unit/test_dashboard.py`, runs in `make test`). It takes
      every metric name and label out of the dashboard's queries, and requires each
      `adaptiveserve_*` one in the gateway's real output, and each `vllm:*` one in **both**
      the mock's output and the committed vLLM 0.34.0 scrape
      (`experiments/raw/w4-main-principal/vllm-metrics-end-a.txt`).
- [x] **Query tests** (`promtool test rules`, run in CI from the Prometheus image) with
      made-up series and known answers. The test reads each query **from the dashboard
      file**: a copy would go on passing after the panel changed.

      | Series | Expected |
      | --- | --- |
      | 100 requests, 20 rejected, 80 in time | Within SLO is 80% |
      | Counters fall to 0 (a gateway restart) | No spike and no negative rate |
      | A target stops answering | No value, not 0 |
      | One request, two attempts | 1 request in panel 1, 2 attempts in panel 11 |

- [x] The dashboard is generated from Python and provisioned read-only. Every panel has a description with its question and what
      trouble looks like.
- [x] Look at it yourself with 2 minutes of load, at laptop width and in both themes.

## W6-5: Drills and runbook

| Fault | How | What the dashboard should show |
| --- | --- | --- |
| A replica dies | `docker compose kill replica-b` | Replicas up 1 of 2 within 15 s. Panel 3: only the streams that had started are cut. Panel 11: retries from replica-b |
| Overload | Load at twice the capacity | "Overdue now" rises first. Panel 1: total flat, "late" or "rejected" grows. Panel 5: queue dominates |
| A replica is slow, not dead | Restart replica-b with 3 times the token delay, at 6 req/s (8 until December 30, which was all it could serve) | Panel 6: replica-b above replica-a. Panel 2 hardly moves. Health stays up: probes cannot see this |
| The cache map is wrong | Restart replica-a with a sixth of the cache the gateway was told about | Panel 8: replica-a's count stays below its prediction |
| Locality backfires | All traffic on one prefix, `--cost-queue-weight 0`, no limit | Panel 7: one replica has all the traffic, perfect cache hits and a growing queue, beside an idle one. Panel 9: only `affinity`, never `load` |
| Metrics are lost | Take replica-b off the Prometheus network | Panel 13 and "Replicas up": one target gone. replica-b's vLLM lines stop and do not fall to 0. Panel 1 does not change |

The fifth is the one this project is about: following the cache with no regard for load.
SIMULATED with the real router and three seeds, one prefix at 13 req/s:

| Queue weight α | Traffic on replica-a after 30 s | Mean first token |
| --- | ---: | ---: |
| 0 (cache only) | 100% | 3.4–6.7 s, and rising |
| 0.1 (Week 4's setting) | 50% | 0.04 s |

So the repair is to restart with α = 0.1, and panel 7 should even out within a minute.
The mocks are not GPUs: find the rate where one mock is overloaded and two are not.

- [x] `deploy/compose/drill.py`: runs one by name and repairs it, or draws one of the six
      or "nothing wrong" without saying which.
- [x] Each fault once, by name: the expected picture, and normal again within 3 minutes of
      the repair.
- [ ] Five blind draws, each with your diagnosis written **before** the reveal. If you get
      one wrong, fix the panel, not the notes, and draw five again.
- [x] `docs/runbook.md`: symptom, panel, likely cause, what to do. One screenshot of the
      fifth drill, labeled as mock. The others are described, so that the blind draws stay blind.

## W6-6: Prometheus inside Slurm jobs

Jobs often run while nobody watches, and a tunnel from a laptop breaks. So record on
the node and look later.

- [x] `start_prometheus` in `common.sh`: runs `$PROMETHEUS_BIN` from `site.env`, on a
      loopback port, scraping every second into `runs/<run>/prometheus/`. If the variable
      is unset, the job runs as before.
- [x] `make observe-run RUN=runs/<run>` opens a **copy** of that data in the local
      Grafana. Set a long retention there, or Prometheus may delete an old run on startup.
- [x] `sanitize.py` skips `prometheus/`. It copies every `*.json` today, and each block
      of recorded data has a `meta.json`.

## GPU-9: Record one real run (about 40 minutes, not in the gate)

Repeat part of a Week 4 round with its frozen settings: P2 at 13 req/s, least-request
and then `cost-aware`, same seed. Add 30 seconds of cancelled streams, and the fifth drill
for 2 minutes with each α.

- [ ] The recorded counts equal `summarize.py`'s for the same run.
- [ ] No panel is empty that had data on the mocks.
- [ ] One screenshot for the portfolio, with no path, host or user name in it.

**If the cluster stays out of reach:** `route-samples.csv` from Week 4 has one sample
per second of in-flight, running, waiting and reserved work. `promtool tsdb
create-blocks-from openmetrics` can load it, which fills panel 4 with real GPU data. Label
it as a replay.

---

## Day by day

| Day | Hours | Work |
| --- | ---: | --- |
| Mon Jan 4 | 3 | W6-0 and PRE-3. Study histograms, then work out by hand why 86 and 95 ms both read as about 98 |
| Tue Jan 5 | 3 | W6-1: two metrics, two panels, ADR 0010, panel check in CI |
| Wed Jan 6 | 3 | W6-2 with its tests |
| Thu Jan 7 | 3 | W6-3, then the contract test and rows 1 and 2 of W6-4 |
| Fri Jan 8 | 2 | Rows 3 and 4, query tests |
| Sat Jan 9 | 2 | W6-5: the six faults by name, then the blind draws |
| Sun Jan 10 | 2 | Runbook, README gate, tag. W6-6 only if there is time |

This is full. If Monday goes to Week 5, W6-6 moves to Week 7.

## What to study

| Topic | Why it matters this week | Time |
| --- | --- | --- |
| Google SRE book, "Monitoring Distributed Systems" | The four golden signals. Match latency, traffic, errors and saturation to rows 1 and 2 | 45 min |
| Prometheus docs, "Histograms and summaries" | Where the error in a p95 comes from, and why quantiles cannot be averaged | 45 min |
| Prometheus docs on `rate()`, counter resets and staleness | Why counters and not gauges, and what a query returns when a target is gone | 30 min |
| vLLM metrics documentation | What the engine measures from where. Compare its first-token time with ours | 30 min |
| Docker docs on `stop` and signals | Why a graceful drain needs both a signal and time | 20 min |

By Sunday you should be able to explain without notes: why flat throughput can hide a
useless service; why the mean of queue time is exact but its p95 is not; why requests
and attempts are counted separately; how good cache hits can make latency worse; and why
panel 10 cannot prove that they did.

## Not this week

- Alertmanager, long-term storage, log or trace collection (Loki, Tempo).
- Panels per request, tenant or prompt. They need labels without a bound, or private data.
- Compose for GPU vLLM. It cannot be tested on this Mac, and the cluster uses Slurm.
- Limits or routing that react to these metrics. The gateway keeps deciding from its own
  state, never from Prometheus.
- Agent workloads and speculation (Week 7).
