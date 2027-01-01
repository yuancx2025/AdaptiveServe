# Runbook: reading the dashboard

Start it with `make observe` (mock data, needs Docker) and open
<http://127.0.0.1:3000>. Read from the top down: are clients fine, where do requests
wait, why does traffic go where it goes, can I trust what I see. The `i` next to a
panel's title says what it answers and what trouble looks like.

Look at the top line first. **Overdue now** moves before everything else: it counts
requests that are waiting right now, while every latency panel only counts a request
when it ends. The top line is the *last moment* of the page's time range, not an average
over it. For a finished run, read panel 1 instead.

## From symptom to cause

| You see | Look at | Likely cause | Do |
| --- | --- | --- | --- |
| "Replicas up" is 1 for the gateway and for Prometheus | 11: the other replica takes all traffic, and for a moment the dotted line shows what it took over. 3: `upstream_error`, only for streams that had started | A replica died | Its log (in a job, `vllm-a.log` or `vllm-b.log`, and `events.csv`). It returns by itself after one good probe |
| "Within SLO" falls, and the total in panel 1 stays flat | 4: requests wait on **both** replicas. 5: queue dominates | Overload, without a limit ("Policy, limit" says none). Throughput looks healthy because the GPUs are busy | Start the gateway with `--max-in-flight 18`, send less, or add a replica |
| "Within SLO" falls, and `rejected` grows in panel 1 | 2: p95 stays under 1 s. 4: both replicas are at the dotted limit, and few requests wait | Overload, with a limit. The limit is doing its work: what it accepts is answered in time | Send less, or add a replica. A higher limit only turns rejected requests into late ones |
| `rejected` starts when a replica goes down | "Replicas up" is 1. 8: cache hits of the other one fall | The survivor has to hold all prefixes in one cache, so it can serve far less than half ([Report 05](reports/05-admission-control.md#why-the-survivor-rejected-half-post-hoc)) | Bring the replica back |
| "Within SLO" falls, and only one replica has a queue | 7: that replica has the traffic and the cache hits. 9: no `load` | The policy follows the cache and ignores load | Raise `--cost-queue-weight` |
| Panel 2 looks fine, users complain about slow text | 6: one replica is above the other | A slow replica. Health checks cannot see this: it answers them. If it is slow enough to fill its 16 slots, a queue follows and it looks like overload. Panel 6 is what tells the two apart | Take it out by hand. In a job, `gpu.csv` shows clocks and throttling |
| Counted cache hits are below predicted ones in panel 8 | Which replica: one or both? | One: its cache is smaller than `--prefix-index-bytes` says, or it was emptied. Both: chat or token-ID prompts, which the index cannot read (9, dashed) | Compare with `kv_cache_size_tokens` in vLLM's `cache_config_info` |
| First-token time rises, queue stays small in panel 5 | 5: prefill, or the rest? | Prefill: new prefixes (8 falls too). The rest: tokenizer, network or gateway (12, 13b). Without `stream: true` it is mostly the time to generate the answer, and nothing is wrong | – |
| vLLM's lines stop, but requests are served | 13a: a target does not answer. "Replicas up": the two numbers differ | Only the metrics are gone | Check the scrape target and its `worker` label, not the replica |
| The gateway's panels stop (1, 2, 3, 9 to 12) and panel 4 falls to 0 | 13a: the gateway does not answer | The gateway is down or its event loop is stuck. If 13a is empty too, it is Prometheus | `curl /healthz`. If that hangs, the loop is blocked |
| "Bugs seen" is not 0 | The gateway's log: level ERROR, or `error` on a request with `internal_error` | `internal_error`: an exception, for example in a routing policy. Otherwise a reservation was released wrongly, and routing used wrong loads until it was repaired | Fix the bug. This is never load |
| Panel 13b: the gateway's time rises and stays up | 12 | The event loop is busy or blocked. Every stream stalls with it | Look for blocking work in a hook or a policy |

## What the outcomes mean

| Outcome | The client got | Counts against the SLO |
| --- | --- | --- |
| `ok` | A complete answer | Only if its first token took over 1 s |
| `no_worker` | 503: no replica is up | yes |
| `rejected` | 429 with `Retry-After`: the replicas are up, but at their limit (`--max-in-flight`) | yes |
| `upstream_error` | 502, or a cut stream: a replica refused, reset or broke off, and it was too late for the other one, or that one failed too | yes |
| `upstream_5xx` | The replica's own error | yes |
| `upstream_idle_timeout`, `request_timeout` | 504, or a cut stream | yes |
| `client_write_error` | A cut stream: the client stopped reading | yes |
| `internal_error` | 503 if the routing policy raised an exception, else a cut or failed answer: a bug in the gateway | yes |
| `client_cancelled` | It hung up | no. vLLM counts no completion and no abort for these. Their tokens are in panel 6 |
| `bad_request`, `upstream_4xx` | An error about its own request | no |
| `cancelled` | A cut stream: the gateway was shutting down | no |

## What the dashboard cannot tell you

- **Which policy is better.** A p95 read from buckets can be off by 16%. On Week 4's P1
  runs 86 and 95 ms both read as about 98. Compare policies with `summarize.py`.
- **Goodput.** That needs both SLOs met by the same request. "In time" checks only the
  first token.
- **Why a reason is slow** (panel 10). `load` is given when the system is busy, so those
  requests are slow anyway.
- **Requests without `stream: true`.** Their first byte comes with the whole answer, so
  they read as late.

## Practice

```bash
make observe
uv run python deploy/compose/drill.py run replica-dies   # break one thing, look, repair
uv run python deploy/compose/drill.py blind --draws 5    # name the fault from the page alone
uv run python deploy/compose/drill.py check              # do all seven still look as described?
```

One run of `check` on December 23, on a laptop with mock workers. "Seen" and "healthy"
are the seconds until every expected sign was there, and until the page was healthy
again after the repair. Each picture was still there 45 s later. `overload-limited` came
with Week 5: that row is from December 30, in a cloud container. `slow-replica` runs at
6 req/s since then. At 8 the slow replica got all it could serve, a queue built up, and in five
of five runs the page showed an overload 45 s later.

| Fault | What gives it away | Seen | Healthy |
| --- | --- | ---: | ---: |
| `replica-dies` | Replicas up: 1. All traffic on the other one | 20 | 36 |
| `overload` | "Overdue now", more late than in time, a queue on both replicas | 14 | 18 |
| `overload-limited` | The same traffic with a limit of 18. Panel 1: rejected grows, late does not. Panel 4: both replicas at the dotted line, not above | 14 | 8 |
| `slow-replica` | Panel 6: one replica at three times the other. Panel 2 and the top line look fine | 12 | 61 |
| `wrong-cache-map` | Panel 8: counted below predicted, on one replica | 26 | 116 |
| `locality-backfires` | Panel 7: one replica with all the traffic, 94% cache hits and a growing queue. The other is idle | 10 | 6 |
| `metrics-lost` | "Replicas up": 2 and 1. One replica's vLLM lines stop, and requests are fine | 8 | 110 |

Where it took one to two minutes, panel 8 was last: it averages over 2 minutes, so the time
before the repair has to leave the window first.

**`locality-backfires`, on mock workers.** At 13:07 the policy stops weighing load. Panel 1
keeps its height and turns late. Panel 7 says why: replica-a has all the traffic, 94%
cache hits and 288 requests waiting, and replica-b is idle.

![The dashboard while one replica has all the traffic (mock data)](images/dashboard-locality-backfires-mock.jpg)

**`overload` and `overload-limited`, on mock workers.** After a minute at 13 req/s the load
rises to 48, about twice what two replicas can serve. Without a limit they answer about
23.5 req/s, which looks healthy, and all of it is late. Each replica has over 1,300 requests, and
the first token takes 40 s:

![Overload without a limit: panel 1 turns late, and the queues grow (mock data)](images/dashboard-overload-mock.jpg)

With `--max-in-flight 18` they answer just as many, and all of it is in time. The other
half of the traffic is rejected at once, so "Within SLO" is 50% and still red. A limit does not
add capacity, it decides who gets it. In panel 4, "in flight" touches the dotted line and never
crosses it:

![The same overload with a limit of 18: in time holds, and the rest is rejected (mock data)](images/dashboard-overload-limited-mock.jpg)

## Finished runs

`make observe-run RUN=runs/<run>` opens what Prometheus recorded inside a Slurm job (set
`PROMETHEUS_BIN` in `site.env`). `make observe-replay RUN=experiments/raw/w4-main-principal`
rebuilds panels 1, 2 and 4 of a Week 4 run from its committed evidence. "Policy, limit" then says
REPLAY: request times are the client's, on a fitted clock. Both use port 3001, so they can
stay open next to the live stack.

**Week 4's first P2 round, replayed from GPU evidence:** round robin, least-request,
prefix-aware and cost-aware, with the same traffic. All four serve about 13 req/s. Only the
last two answer in time once their caches are warm.

![Four policies on the replayed Week 4 run](images/dashboard-week4-replay.jpg)
