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

**Reservations.** A `Picker` has three methods:

- `pick()` selects and reserves, with the reservation as its last step. Nothing
  in it awaits, so select-then-reserve is atomic with respect to every other
  request on the one event loop (0004). No lock is needed while the gateway
  stays one process with one loop. If `pick()` raises, nothing was reserved,
  and the proxy answers 503.
- `release(rs)` frees the slot once the worker is done with the request and
  **before the client can see the end of the response**: after the last
  upstream byte and before the final body message, or before the gateway sends
  its own 502 or 504. A request cut short (client gone, write timeout,
  shutdown) frees it first thing in `_finish`, which runs in `__call__`'s
  `finally` after the `TaskGroup` in `_serve` has closed everything.
  `rs.slot_held` makes the release happen once, whichever path comes first.
- `record(rs)` counts the outcome, in `_finish`. It is separate because the
  final write to the client can still fail after the slot is free.
- `Registry.release` never raises. An unknown worker or a release with no
  reservation is logged as an error and the count is clamped at zero.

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
two interval-plus-timeout cycles. Scheduling delays can add time. (Since Week 5
a refused connection does not wait for this; see the amendment below.)

## Amendment (Dec 15, 2026): free the slot before the client sees the end

Until Week 3, `release` ran only in `_finish`, after the final body message.
A client can send its next request as soon as it has that message, so the next
pick could count a request that was over. In a closed loop at full capacity,
least-request then saw a false tie and could choose the full replica. With 32
clients on two mock workers, 43–105 of 448 picks saw 32 or more requests in
flight; with the early release, none did.

One case remains. A response with a `Content-Length` ends, for the client, at
its last byte, which the gateway relays before it learns that the upstream is
done. Streams are chunked and not affected.

## Amendment (Dec 29, 2026): a refused connection takes a worker out at once

Two failed probes take 2–4 s. In that time a dead worker is the most attractive
one: its requests fail at once, so its in-flight count stays at 0 and
least-request keeps choosing it. Against mocks at 10 requests/s, 27 of 30
requests failed before the exclusion (round robin: 15 of 30). In Week 2's drill
on real vLLM it was 12 requests in 3.3 s.

A refused connection is not ambiguous like a slow probe. The operating system
says that nothing listens there. So the proxy reports it (`Picker.refused`), and
`Registry.record_refused` marks an `up` worker `down` without waiting for the
threshold. It counts as a health change, with reason `refused`: an `lru` prefix
index forgets that worker's cache ([0006](0006-prefix-routing.md)), and a
benchmark run with one is invalid. The next good probe brings the worker back.
An event feed does not depend on this: it notices a new engine process by itself
([0008](0008-engine-cache-events.md)).

The request that was refused is tried once more, on another worker
([0003](0003-streaming-timeouts.md)). Each attempt has a reservation of its own:
`pick(exclude=...)` takes the second one before the first is released, with no
`await` in between, so a request that is cancelled holds exactly one of them. The
first worker's outcome is recorded when its attempt ends.

Only `ConnectionRefusedError` counts. httpx raises the same `ConnectError` when
the gateway itself has no file descriptors left, and taking that for a dead
worker would take every worker out. Resets, timeouts and `5xx` still change
nothing: vLLM's `/health` fails by itself when its engine dies.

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
