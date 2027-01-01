# 0010: Gateway metrics

Status: accepted (Dec 23, 2026).

## Context

Until now, what went wrong was read from the request log after a run. Week 6
wants it on a dashboard while it happens (docs/plans/week6-observability.md),
so Prometheus needs numbers from the gateway. vLLM's own metrics are not
enough. In Week 2's drill no completion or abort counter moved for a cancelled
stream, and vLLM cannot say why the router chose it. Most of the answer already
sits in the registry and the router. Answering a scrape runs on the same event
loop as the streams, so no stream moves while it runs.

## Decision

**Hand-written text.** `gateway/metrics.py` writes the Prometheus text format
itself. A prototype and a `prometheus_client` collector over the same state
gave identical samples:

| Per scrape | 2 workers | 8 workers |
| --- | ---: | ---: |
| Hand-written prototype | 0.08 ms | 0.23 ms |
| `prometheus_client` collector | 0.85 ms | 3.0 ms |

The limit we set is 1 ms with two workers. The final code exports more series than
the prototype. Rendering them takes 0.10 ms with two workers (265 lines, p99
0.11 ms) and 0.28 ms with eight (799 lines). Beside 64 live streams (3,000
chunks/s), in alternating windows of one run:

| Scrapes | Loop delay p99 | `pick()` p99 | CPU, share of a core |
| --- | ---: | ---: | ---: |
| none | 1.95 ms | 0.29 ms | 21.2% |
| 1 per second | 1.82 ms | 0.47 ms | 21.8% |
| 10 per second | 1.96 ms | 0.22 ms | 21.2% |

No effect stands out from the noise. All of these are laptop numbers.
`prometheus_client` is in the `dev` group only, where its
parser checks our output.

**Worker state is read when Prometheus asks.** It comes from
`Router.snapshot()`, the call behind `/debug/workers`, so the two cannot
disagree and no hook has to keep a gauge in step. `Metrics` holds only what
nobody else knows: outcomes per request, streams cut, first-byte times, prompts
the index could not read, and the list of open requests. `Registry` counts the
ledger errors it repairs, because the repair removes the evidence.

**Requests and attempts are separate metrics.** `adaptiveserve_requests_total`
is what clients saw, `adaptiveserve_attempts_total` what each worker did. They
already differ: a request that found no worker is a request without an attempt.
Once the gateway retries, one request can have two attempts, and one counter
for both would show an error that no client ever saw.

**The first-byte time is recorded when the request ends**, and only if it ended
`ok`. So the histogram's count equals the number of `ok` completions and chat
requests, and "in time", "late" and the other outcomes add up to all requests.
The price is delay: a worker that hangs shows nothing until the idle timeout,
60 s by default. `adaptiveserve_worker_overdue_requests` covers that gap. At scrape
time it counts the requests that are at a worker, arrived more than 1 s ago and
have no first byte. 1 s is the objective, and a bucket bound of the histogram.

**Every series exists from the start, at 0.** `rate()` cannot see the first
event of a series that starts with it, so the first failure would be missed.
Outcomes and reasons come from their enums, so a new member appears by itself.
No label takes a value from a client: paths become `completions`, `chat` or
`other`.

**A metrics hook never raises and never awaits.** `stream_end` runs in the
proxy's `finally` block, where an exception would lose the request's log line.

**The limit is always exported, as 0 when there is none** (added in Week 5), like every
other series. The dashboard draws it only above 0, because a line at 0 would read as "no
request is allowed". Retries are counted by the worker that failed, because that is the one
to look at.

## Alternatives

- **A `prometheus_client` collector in the gateway.** Less code to own, but a
  third runtime package, and 0.85 ms is already close to the limit.
- **Record the first byte when it is sent.** Fresher, but a stream that is cut
  later would count as answered and as failed.
- **Take the open requests from the in-flight count.** The registry knows how
  many there are, not when each arrived.

## Consequences

- We own the format. The library's parser is lenient, so the tests also check
  what it lets through: lines of one metric apart, a series exported twice, a
  missing HELP or TYPE.
- Without `stream: true` the first byte comes with the whole answer, so a
  request that takes over 1 s reads as late and as overdue. Our benchmarks all
  stream.
- "Overdue" stops at the first byte. A stream that stalls later does not show
  until the idle timeout cuts it.
- The counters live in one process, like all routing state (0005). They start
  at 0 on a restart, which `process_start_time_seconds` shows.
- Only `/v1/*` requests are counted. A scrape or a health check is not one.
- The time per scrape grows with the number of series, which is mostly
  workers × reasons × buckets.
