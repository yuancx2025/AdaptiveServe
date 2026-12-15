# 0005: Routing state: worker registry, reservations and health

Status: accepted (Dec 14, 2026).

## Context

Week 2 puts two vLLM replicas behind the gateway. Least-request routing needs
an in-flight count per worker that is right at every pick: a count that is
read, then updated after an `await`, lets concurrent requests all see the
same "least busy" worker. A reservation that is never released skews every
later pick; one released twice hides real load. Routing also needs to know
which workers can take traffic, without one slow probe under load taking a
busy replica out of a benchmark.

## Decision

**State.** `gateway/registry.py` holds one `WorkerState` per configured
worker: health, in-flight count, consecutive probe failures, a count of
health changes and per-outcome totals. Only the registry mutates it, only on
the gateway's event loop. `/debug/workers` shows it read-only.

**Reservations.** A `Picker` has two methods:

- `pick()` selects and reserves, with the reservation as its last step. Nothing
  in it awaits, so select-then-reserve is atomic with respect to every other
  request on the one event loop (0004). No lock is needed while the gateway
  stays one process with one loop. If `pick()` raises, nothing was reserved,
  and the proxy answers 503.
- `release(rs)` is called by the proxy, first thing in `_finish`, exactly when
  `rs.worker` is set. `_finish` runs in `__call__`'s `finally`, after the
  `TaskGroup` in `_serve` has closed the relay, the disconnect watcher and the
  upstream response, so it covers success, upstream errors, timeouts, client
  disconnects and the request task being cancelled at shutdown.
- `Registry.release` never raises. An unknown worker or a release with no
  reservation is logged as an error and the count is clamped at zero. Every
  release adds one to the outcome totals, so a double release shows up there.

Release is part of the `Picker` interface rather than a `stream_end` hook, so
a proxy built without the right hook cannot leak slots. Hooks stay for
instrumentation.

**Policies.** A policy is a pure function from the up workers, rotated to
start after the last pick, to one of them. Round robin takes the first.
Least-request takes the first with the fewest in-flight requests, so ties
rotate. A fixed "first worker wins" tie-break would send every request to one
replica at concurrency 1.

**Health.** `gateway/health.py` probes `GET /health` on every worker
concurrently, with a 1 s timeout by default on its own HTTP client. It sleeps
2 s after each round finishes, so a slow round adds its runtime to the cadence. The first round
runs during startup, before the gateway takes traffic. Each worker is a
three-state machine in the registry:

| from \ probe | ok | fail |
|---|---|---|
| unknown | up | down |
| up | up (failures reset) | down once failures in a row reach the threshold (default 2) |
| down | up | down |

Only `up` workers get new requests. The threshold exists because vLLM answers
`/health` on the same event loop that streams every response: under load one
probe can time out on a healthy replica. A health change never touches
in-flight counts; requests already running end on their own. Every change is
logged (`worker health changed`) and counted, and a change during a measured
benchmark run makes the run invalid. With the defaults, fast failures and fast peers normally take about 2–4 s
to detect. If probes consume their full timeout, budget up to about 7 s
from the fault, including the remainder of the preceding probe round and
two interval-plus-timeout cycles. Scheduling delays can add time. There is
no passive mark-down from failed requests and no retry this week.

## Consequences

- `test_request_lifecycle` checks, for every way a request can end, that the
  reservation count returns to 0 and exactly one outcome was recorded.
- An in-flight count is gateway-assigned unfinished work, not what the GPU is
  running: vLLM queues requests above `--max-num-seqs`. On the cluster the
  route sampler compares the two.
- Least-request counts requests, not tokens or replica capacity. With
  identical replicas and fixed-length requests it should match round robin;
  it should differ with variable output lengths or unequal replicas.
- More gateway processes would each hold their own counts. The gateway must
  stay one process (CLAUDE.md).
