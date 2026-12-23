# Week 6 plan: an observable, reproducible deployment (v0.6)

Written December 23, 2026. Week 6 runs January 4–10, 2027. Budget: 18 hours of
active work (3 study, 3 buffer for Week 5, 12 implementation and drills). No GPU
is needed for the gate.

**Question.** When something goes wrong, can you tell what, where and why from one
page, without reading logs? Until now every answer came after the run, from
`summarize.py`. Week 6 makes the same facts visible while traffic is flowing, and
makes the whole stack start with one command.

**Proposed gate for v0.6.**

1. **Reproducible.** From a clean clone, one command starts two mock replicas, the
   gateway, a load generator, Prometheus and Grafana. The dashboard is there without
   a click, and a script confirms that every panel returns data within 2 minutes.
2. **True.** After a run, the gateway's `/metrics` agrees exactly with its request
   log and with `/debug/workers`. Every request is counted once, whatever its outcome.
3. **Harmless.** Answering a scrape holds the event loop for less than 1 ms with two
   workers. Gateway CPU and routing p99 do not change measurably when it is scraped.
4. **Useful.** A script injects one of four faults without saying which. You name the
   fault from the dashboard alone, within 2 minutes, four times out of four.

Recording a real GPU run (GPU-9) is wanted but is **not** part of the gate, because
cluster access is uncertain. Without it, call the dashboard "tested on mock workers,
with queries checked against a real vLLM scrape", and nothing stronger.

## What I checked, and what it changes

Sources: the code on `main` (`8e480db`), the committed evidence, the
[Week 5 plan](https://github.com/yuancx2025/AdaptiveServe/pull/20) (still a draft),
and throwaway scripts that are not committed. Docker was not running, so **nothing
here has been tried in Prometheus or Grafana yet**.

| Assumption | What I found | Effect on the plan |
| --- | --- | --- |
| Throughput tells you if the system is healthy | It hides overload. In Week 4's first P2 round, all four policies completed 12.4–12.9 req/s. The share answered within 1 s was 22%, 1%, 88% and 89% | The first panel shows what happened to each request, not how many there were |
| vLLM's metrics cover outcomes | They miss cancellations. In Week 2's drill a cancelled stream raised vLLM's first-token count from 6 to 7, but no completion or abort counter moved | Outcomes come from the gateway |
| Percentiles of vLLM's queue time show queueing | Its first bucket ends at 300 ms, and about 73% of Week 4's requests fell in it | Use means (`_sum / _count`), which are exact |
| We can chart the 40 ms TPOT SLO from vLLM | Its buckets jump from 25 to 50 ms | Show the mean. Exact TPOT goodput stays in the reports |
| Any histogram gives a usable p95 | On Week 4's TTFTs, vLLM's own buckets overstate p95 by up to 46%. The buckets proposed below stay within 16% | Our own buckets for time to first byte |
| The dashboard can compare policies | No. After the warm-up on P1, least-request had a p95 of 86 ms and cost-aware 95 ms. The histogram says 98 and 99 | The dashboard finds trouble. Reports compare policies |
| Goodput can be charted live | Goodput needs both SLOs on the **same** request. Two separate histograms cannot say that | Chart "answered within the TTFT SLO", and never call it goodput |
| KV-cache usage belongs on the page | It never passed 28% on GPUs, with 0 preemptions in all 21 end-of-run scrapes | Left out. It would be a flat line |
| GPU utilization belongs on the page | `nvidia-smi` reported 100% with 2 MiB in use, before vLLM had loaded | Left out. It says "busy", not "useful" |
| `/metrics` might slow the streams | A hand-written prototype rendered 186 series in 30 µs (p99 41 µs). One observation takes 0.07 µs | No thread, no cache, no new dependency |
| The mock can feed the dashboard | It always reports 0 waiting, and has no queue, prefill or TPOT histograms | W6-2 gives it slots and those three histograms |
| Containers stop like our jobs do | Docker kills a container after 10 s. The gateway may drain for 30 s, then 5 more | `stop_grace_period: 40s`, or `docker compose down` cuts streams |
| Scraped data is safe to show | vLLM's `model_name` label is the full cluster path of the model | Drop that label at scrape time, before it reaches a screenshot |

## The dashboard

One page, read from top to bottom: **are clients fine, where do requests wait, is
routing doing its job, can I trust the gateway?** Every panel answers one question.
Replica-a and replica-b keep the same colors everywhere.

```text
┌ Within SLO ┬ Requests/s ┬ Not served ┬ Replicas up ┬ Bugs seen ┬ Policy ─────┐
├ CLIENTS ───┴────────────┴──┬─────────┴─────────────┼───────────┴─────────────┤
│ 1 What happened to requests│ 2 Time to first token │ 3 Not served, by reason │
├ WAITING ───────────────────┼───────────────────────┼─────────────────────────┤
│ 4a replica-a: load         │ 4b replica-b: load    │ 5 Where first-token     │
│                            │                       │   time goes             │
│                            │                       │ 6 Time per output token │
├ ROUTING ───────────────────┼───────────────────────┼─────────────────────────┤
│ 7 Cache hits: predicted    │ 8 Why each replica    │ 9  Reserved work        │
│   and counted              │   was chosen          │ 10 Attempts per replica │
├ GATEWAY (collapsed) ───────┼───────────────────────┼─────────────────────────┤
│ 11 CPU, share of one core  │ 12 Routing time p99   │ 13 Scrape time          │
└────────────────────────────┴───────────────────────┴─────────────────────────┘
```

### What each panel tracks

| # | Panel | Shows | Source | Trouble looks like |
| --- | --- | --- | --- | --- |
| – | Within SLO | Share of requests answered in full with a first token within 1 s. Rejected and failed requests count as misses | gateway | Under 95% |
| – | Requests/s, not served | Finished requests, and the share rejected or failed | gateway | Not served above 1% |
| – | Replicas up | Up according to the gateway, and reachable by Prometheus | both | The two disagree, or fewer than 2 |
| – | Bugs seen | Internal errors plus ledger corrections | gateway | Anything but 0 |
| 1 | What happened to requests | Stacked req/s: in time, late, rejected, failed, cancelled | gateway | The total stays flat while "late" grows |
| 2 | Time to first token | p50, p95, p99, with a line at 1 s | gateway | p95 leaves p50 behind |
| 3 | Not served, by reason | Every outcome except `ok`, as counts, and streams cut mid-way | gateway | `upstream_error`: a replica. `no_worker`: all of them. `rejected`: the limit |
| 4 | Replica load | Requests the gateway has in flight, over vLLM's running and waiting, with lines at 16 slots and at the Week 5 limit | both | Waiting above 0 for long, or one replica full and the other idle |
| 5 | Where first-token time goes | Mean queue, prefill and everything else, stacked | both | Queue dominates: overload. Prefill: cache misses. The rest: gateway, network or tokenizer |
| 6 | Time per output token | Mean per replica, with a line at 40 ms | vLLM | One replica slower than the other |
| 7 | Cache hits | Per replica, the gateway's prediction and vLLM's count | both | A gap above 5 points: routing follows a wrong map |
| 8 | Why each replica was chosen | Share of `affinity`, `load`, `no_match`, `spill` | gateway | No `load` at all: the policy never weighs load |
| 9 | Reserved work | Estimated prefill and decode tokens per replica | gateway | Not back to 0 when idle, or lopsided for long |
| 10 | Attempts per replica | Attempts by worker and outcome, and retries | gateway | A failing replica that gets more traffic |
| 11 | CPU | Share of one core, with a line at 70% | gateway | Near 70%: the single event loop is the limit |
| 12 | Routing time | p99 of `pick()`, with a line at 1 ms | gateway | Above 1 ms |
| 13 | Scrape time | How long each target took to answer | Prometheus | The gateway's rises: its event loop is stalled |

Panel 13 costs nothing. Prometheus records `scrape_duration_seconds` for every
target, and the gateway answers a scrape on the same loop that relays every stream.

Two annotations mark the timeline: a replica changed health, and a process restarted.
Both use counters, not the current state, because a replica that goes down and comes
back between two scrapes would otherwise leave no trace.

### Would it have shown what we already learned the hard way?

| What happened | How we found out | Panel |
| --- | --- | --- |
| Week 4 pilot, P2 at 20 req/s with cost-aware: 15.1 req/s served, goodput 0.0 | `summarize.py`, after the run | 1: most of it late (the median first token took 5.5 s) |
| Week 4: the full-run p95 mostly measured the cold start | A review the next day | 2: a spike in the first 30 s, then flat |
| Week 4: cost-aware never weighed load on P2 | The same review | 8: no `load` |
| Week 4: up to 40 requests waiting on one replica under least-request | Route samples | 4 and 5 |
| Week 2: a dead replica got 12 more requests in 3.3 s | The drill's own analysis | 10, and the health annotation |

I rebuilt Week 4's first P2 round this way from the committed evidence. Panels 1, 2,
4 and 9 separate the policies at a glance. Panel 7 shows why: vLLM counted 60–63%
cache hits under round robin and least-request, and 88–89% under the other two. Panel 8
is empty for the first two, because they never give a reason.

### Queries that are easy to get wrong

```promql
# 1. In time, and late. Bucket labels are "1.0", not "1": Prometheus 3 normalizes them.
sum(rate(adaptiveserve_ttfb_seconds_bucket{le="1.0"}[$__rate_interval]))
sum(rate(adaptiveserve_ttfb_seconds_count[$__rate_interval]))
  - sum(rate(adaptiveserve_ttfb_seconds_bucket{le="1.0"}[$__rate_interval]))

# Within SLO. Requests that are the client's own doing are left out of the total.
sum(rate(adaptiveserve_ttfb_seconds_bucket{le="1.0"}[$__rate_interval]))
  / sum(rate(adaptiveserve_requests_total{endpoint!="other",
      outcome!~"bad_request|upstream_4xx|client_cancelled|cancelled"}[$__rate_interval]))

# 2. Add up the buckets first, then take the quantile. Never average two p95s.
histogram_quantile(0.95, sum by (le) (rate(adaptiveserve_ttfb_seconds_bucket[$__rate_interval])))

# 5. Means can be subtracted from each other. Percentiles cannot.
sum(rate(vllm:request_queue_time_seconds_sum[$__rate_interval]))
  / sum(rate(vllm:request_queue_time_seconds_count[$__rate_interval]))

# 7. One is in bytes and the other in tokens, but a share has no unit. The fixed
# window is long because vLLM counts a prompt when it starts it, not when it is sent.
sum by (worker) (rate(adaptiveserve_matched_bytes_total[2m]))
  / sum by (worker) (rate(adaptiveserve_prompt_bytes_total[2m]))
sum by (worker) (rate(vllm:prefix_cache_hits_total[2m]))
  / sum by (worker) (rate(vllm:prefix_cache_queries_total[2m]))
```

## What the gateway exports

Everything the registry and router already hold is **read when Prometheus asks**, so
no second copy can drift from the first. Only the metrics marked "new" keep state of
their own, updated once per request in the `stream_end` hook that ADR 0002 set aside
for this.

| Metric | Type | Labels | From |
| --- | --- | --- | --- |
| `adaptiveserve_requests_total` | counter | `endpoint`, `outcome` | new |
| `adaptiveserve_streams_cut_total` | counter | `outcome` | new, `rs.truncated` |
| `adaptiveserve_ttfb_seconds` | histogram | `worker` | new, only for `ok` completions and chat |
| `adaptiveserve_routing_seconds` | histogram | – | new, `routing_duration_ms` |
| `adaptiveserve_retries_total` | counter | `first_worker` | new, needs W5-2 |
| `adaptiveserve_attempts_total` | counter | `worker`, `outcome` | `WorkerState.outcomes` |
| `adaptiveserve_worker_up` | gauge | `worker` | `WorkerState.health` |
| `adaptiveserve_worker_transitions_total` | counter | `worker` | `WorkerState.transitions` |
| `adaptiveserve_worker_in_flight` | gauge | `worker` | `WorkerState.in_flight` |
| `adaptiveserve_worker_reserved_tokens` | gauge | `worker`, `kind` | the work ledger |
| `adaptiveserve_worker_limit` | gauge | `worker` | needs W5-3 |
| `adaptiveserve_prompt_bytes_total`, `adaptiveserve_matched_bytes_total` | counter | `worker` | `PrefixIndex` |
| `adaptiveserve_route_reasons_total` | counter | `worker`, `reason` | `Router._reasons` |
| `adaptiveserve_ledger_corrections_total` | counter | – | new, in `Registry.release` |
| `adaptiveserve_info` | gauge, always 1 | `policy` | `Router.name` |
| `process_cpu_seconds_total`, `process_start_time_seconds` | – | – | `time.process_time()` |

- **Requests and attempts are different things.** From Week 5 on, a retried request is
  one request and two attempts. Counting only attempts would show an error that no
  client ever saw.
- **Why count ledger corrections?** The registry repairs a leak as soon as the replica
  is idle, so the leak disappears from panel 9. The log line is the only sign today.
- **Every outcome is exported from the start, at 0.** `rate()` cannot see the first
  event of a series that did not exist before it, so the first failure would be missed.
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
| Hand-written `/metrics` | About 100 lines, keeps uvicorn and httpx as the only runtime packages, and most values already live in the registry | `prometheus_client`: tested by others, but a new package in the request path |
| Time to first byte is recorded when the request ends | Then its count equals the count of `ok` requests, and panel 1's parts add up to the total | At the first byte: a few seconds fresher, but a stream cut later would count as both answered and failed |
| One dashboard | Four rows are quicker to learn than four pages | One per audience |
| Same port as the API | No second server | A private port, once the gateway faces real users |
| No alerts | Nobody is on call for this project. The thresholds are drawn on the panels | Alertmanager |

## Order

| ID | What | Needs | Files |
| --- | --- | --- | --- |
| W6-0 | Buffer: finish Week 5, repo to Week 6 | – | `CLAUDE.md`, `README.md` |
| PRE-3 | Docker images, and is Prometheus allowed on the cluster? | – | – |
| W6-1 | Gateway `/metrics`, ADR 0010 | W6-0 | `gateway/` |
| W6-2 | Slots and histograms in the mock | W6-0 | `mockworker/` |
| W6-3 | Compose stack and load generator | W6-1, W6-2, PRE-3 | `deploy/compose/`, `Dockerfile` |
| W6-4 | Dashboard, contract test, panel check | W6-3 | `deploy/compose/grafana/`, `tests/` |
| W6-5 | Fault drills and runbook | W6-4 | `deploy/compose/`, `docs/runbook.md` |
| W6-6 | Prometheus inside Slurm jobs | W6-4 | `deploy/slurm/`, `benchmarks/sanitize.py` |
| GPU-9 | Record one real run (not in the gate) | W6-6 | cluster, 2 GPUs |

W6-1 and W6-2 touch different files and can run in parallel. Each row is one pull
request.

**If time runs short, cut in this order:** GPU-9, W6-6, panels 11–13, then the fourth
drill. **Never cut:** the contract test, the exact match between metrics and log, and
the blind drills.

---

## W6-0: Buffer, and set the repo to Week 6

- [ ] Finish what is left of Week 5. If GPU-8 slipped, it can run beside this week.
- [ ] W5-1 to W5-3 are merged. Without them the limit, `rejected`, `spill` and
      retries do not exist, and panels 1, 3, 4, 8 and 10 lose those series.
- [ ] Decide on PR #19 before W6-2. It rewrites much of `mockworker/`.
- [ ] `CLAUDE.md`: current week and gate, and a metrics invariant (W6-1 states it).
- [ ] `README.md`: Week 6 checklist that links this plan.

**Verify:** `make test`, `make lint`, `make smoke` pass on `main` first.

## PRE-3: Images and cluster

- [ ] Start Docker Desktop. Pull Prometheus (3.13 is the current long-term release) and
      Grafana 13, and pin both **by digest**, so that a rebuild in March gives the same
      stack.
- [ ] Confirm the provisioning key for the data source's scrape interval (I expect
      `jsonData.timeInterval`). Grafana assumes 15 s, and does not read Prometheus's
      configuration. `$__rate_interval` is four times that value, so with 5 s scrapes the
      default makes every window three times too wide.
- [ ] On the cluster: may a job run the Prometheus binary from scratch storage?

## W6-1: Gateway `/metrics`

**Changes.**

- `gateway/metrics.py`: a counter, a histogram, `observe(rs)` for the `stream_end` hook,
  and `render(router)`, which builds the text.
- `__main__.py` passes `Hooks(stream_end=metrics.observe)`. `app.py` serves
  `GET /metrics`, with or without `--worker`. It never goes through the proxy, so a
  scrape reserves nothing.
- `Registry` counts its own corrections. It logs them today.
- `docs/decisions/0010-metrics.md`: why hand-written, why read at scrape time, why
  requests and attempts are separate.
- **New invariant:** `observe` never raises and never awaits. It runs in the proxy's
  `finally` block, so an exception there would lose the request's log line.

- [ ] **Unit:** one test per outcome, through `test_request_lifecycle`: exactly one
      request counted, and `ttfb_seconds_count` equals `requests_total{outcome="ok"}` over
      the completions and chat endpoints.
- [ ] **Unit:** a worker ID with a quote and a backslash is escaped. `parse_worker_id`
      allows both, and either would break the whole scrape.
- [ ] **Unit:** a path the client made up lands in `endpoint="other"`.
- [ ] **E2E:** 200 mixed requests (ok, cancelled, crashed, rejected). `/metrics`, the
      request log and `/debug/workers` agree exactly.
- [ ] **Live (`verify`):** new feature file `metrics.md`.
- [ ] **Perf:** rendering stays under 1 ms at p99 with two workers (prototype: 0.04 ms).
      Measure routing p99 and CPU on `main` first, then with a scrape every second. A
      change above 1 point of CPU fails.

**Read closely:** `observe`, and where the proxy calls it.

## W6-2: Slots and histograms in the mock

- [ ] `--max-running N` (default 0, unlimited, as now). Request N+1 waits, and
      `vllm:num_requests_waiting` finally moves.
- [ ] `vllm:request_queue_time_seconds`, `vllm:request_prefill_time_seconds` and
      `vllm:request_time_per_output_token_seconds`, with vLLM's bucket bounds and labels.
      Record them when a request finishes and not when it is cancelled, as vLLM does.
- [ ] **Unit:** 20 requests at 16 slots: 16 running, 4 waiting. A cancelled waiter frees
      its place.

## W6-3: Compose stack

```text
load ──► gateway:8080 ──► mock-a:8000, mock-b:8000
              ▲                  ▲
              └── prometheus ────┘ ◄── grafana:3000
```

- [ ] One image for the gateway and the mocks, built with `uv sync --frozen --no-dev`.
      `.dockerignore` keeps out `runs/`, `.git`, `.venv` and `deploy/slurm/site.env`:
      `COPY . .` would otherwise put private files in an image layer.
- [ ] Every port is published on `127.0.0.1` only. Grafana allows anonymous viewing.
- [ ] `stop_grace_period: 40s` for the gateway, and its command in exec form, so that
      SIGTERM reaches Python and not a shell.
- [ ] Prometheus scrapes every 5 s. Each vLLM target gets a static label
      `worker: replica-a`, equal to the gateway's worker ID. Without it no query can put
      both views of a replica side by side. `model_name` is dropped here.
- [ ] Load generator: Poisson arrivals, shared prefixes, a rate you can change. Use
      `benchmarks/trace_client.py` if PR #19 is merged, else a small httpx script.
- [ ] `make observe` starts everything, `make observe-down` stops it.

**Verify:** a fresh clone in an empty directory reaches a live dashboard with
`make observe` alone. During `docker compose stop gateway`, a 20-second stream finishes.

## W6-4: Dashboard and its tests

A dashboard fails silently: a renamed metric is an empty panel, not an error. Two
checks turn that into a failure.

- [ ] **Contract test** (`tests/unit/test_dashboard.py`, runs in `make test`). It takes
      every metric name and label out of the dashboard's queries, and requires each
      `adaptiveserve_*` one in the gateway's real output, and each `vllm:*` one in **both**
      the mock's output and the committed vLLM 0.34.0 scrape
      (`experiments/raw/w4-main-principal/vllm-metrics-end-a.txt`).
- [ ] **Panel check** (`deploy/compose/check.py`, run in CI). It sends every query to the
      live Prometheus and fails if one returns nothing.
- [ ] The dashboard is a JSON file in the repo, provisioned read-only. Edit in the
      browser, export, commit. Every panel has a description with its question and what
      trouble looks like.
- [ ] Look at it yourself with 2 minutes of load, at laptop width and in both themes.

## W6-5: Drills and runbook

| Fault | How | What the dashboard should show |
| --- | --- | --- |
| A replica dies | `docker compose kill mock-b` | Replicas up 1 of 2 within 15 s. Panel 3: only the streams that had started are cut. Panel 10: retries from replica-b |
| Overload | Load at twice the capacity | Panel 1: total flat, "late" or "rejected" grows. Panel 4: both at the limit. Panel 5: queue dominates |
| A replica is slow, not dead | Restart mock-b with 5 times the token delay | Panel 6: replica-b above replica-a. Health stays up: probes cannot see this |
| The cache map is wrong | `POST /reset_prefix_cache` on mock-a during load | Panel 7: replica-a's count drops while the prediction does not |

- [ ] `deploy/compose/drill.py`: runs one by name, or a random one without saying which.
- [ ] Four blind drills, each with your diagnosis written **before** the reveal. If you
      get one wrong, fix the panel, not the notes.
- [ ] `docs/runbook.md`: symptom, panel, likely cause, what to do. One screenshot per
      drill, labeled as mock.

## W6-6: Prometheus inside Slurm jobs

Jobs often run while nobody watches, and a tunnel from a laptop breaks. So record on
the node and look later.

- [ ] `start_prometheus` in `common.sh`: runs `$PROMETHEUS_BIN` from `site.env`, on a
      loopback port, scraping every second into `runs/<run>/prometheus/`. If the variable
      is unset, the job runs as before.
- [ ] `make observe-run RUN=runs/<run>` opens a **copy** of that data in the local
      Grafana. Set a long retention there, or Prometheus may delete an old run on startup.
- [ ] `sanitize.py` skips `prometheus/`. It copies every `*.json` today, and each block
      of recorded data has a `meta.json`.

## GPU-9: Record one real run (about 40 minutes, not in the gate)

Repeat part of a Week 4 round with its frozen settings: P2 at 13 req/s, least-request
and then `cost-aware`, same seed. Add 30 seconds of cancelled streams.

- [ ] The recorded counts equal `summarize.py`'s for the same run.
- [ ] No panel is empty that had data on the mocks.
- [ ] One screenshot for the portfolio, with no path, host or user name in it.

**If the cluster stays out of reach:** `route-samples.csv` from Week 4 has one sample
per second of in-flight, running, waiting and reserved work. `promtool tsdb
create-blocks-from openmetrics` can load it, which fills panels 4 and 9 with real GPU
data. Label it as a replay.

---

## Day by day

| Day | Hours | Work |
| --- | ---: | --- |
| Mon Jan 4 | 3 | W6-0 and PRE-3. Study histograms, then work out by hand why 86 and 95 ms both read as about 98 |
| Tue Jan 5 | 3 | W6-1 with its tests, ADR 0010 |
| Wed Jan 6 | 3 | W6-2, then start W6-3 |
| Thu Jan 7 | 3 | Finish W6-3. The contract test first, then rows 1 and 2 of the dashboard |
| Fri Jan 8 | 2 | Rows 3 and 4, panel check in CI |
| Sat Jan 9 | 2 | Drills, blind runs, runbook |
| Sun Jan 10 | 2 | W6-6 if there is time, README gate, tag |

## What to study

| Topic | Why it matters this week | Time |
| --- | --- | --- |
| Google SRE book, "Monitoring Distributed Systems" | The four golden signals. Match latency, traffic, errors and saturation to rows 1 and 2 | 45 min |
| Prometheus docs, "Histograms and summaries" | Where the error in a p95 comes from, and why quantiles cannot be averaged | 45 min |
| Prometheus docs on `rate()` and counter resets | Why counters and not gauges, and why a restart does not show as a negative rate | 30 min |
| vLLM metrics documentation | What the engine measures from where. Compare its first-token time with ours | 30 min |
| Docker docs on `stop` and signals | Why a graceful drain needs both a signal and time | 20 min |

By Sunday you should be able to explain without notes: why flat throughput can hide a
useless service; why the mean of queue time is exact but its p95 is not; why requests
and attempts are counted separately; and why the predicted and counted cache hits must
come from two different processes.

## Not this week

- Alertmanager, long-term storage, log or trace collection (Loki, Tempo).
- Panels per request, tenant or prompt. They need labels without a bound, or private data.
- Compose for GPU vLLM. It cannot be tested on this Mac, and the cluster uses Slurm.
- Limits or routing that react to these metrics. The gateway keeps deciding from its own
  state, never from Prometheus.
- Agent workloads and speculation (Week 7).
