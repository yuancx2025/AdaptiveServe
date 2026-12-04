# 0002: Hand-rolled copy loop instead of httputil.ReverseProxy

Status: accepted (Dec 1, 2026)

## Context

`httputil.ReverseProxy` streams well (`FlushInterval: -1`), but it hides the
moments later weeks need to act on.

## Decision

Write the proxy loop directly (`gateway/proxy`), exposing hooks at:

| Hook | Used for |
|---|---|
| WorkerPicked | in-flight reservation (Week 2), prefix index update (Week 3) |
| FirstByte | gateway-side TTFT; the point after which retry is no longer safe (Week 5) |
| StreamEnd | release the reservation on every path; latency metrics (Week 6) |
| Failure | worker health and error counters (Weeks 2 and 5) |

The request body is read into memory (with an 8 MiB cap) so Week 3 can hash
the prompt prefix and Week 5 can resend it to another worker before the first byte.

## Consequences

About 300 lines we own and must test: hop-by-hop headers, flushing,
cancellation and error classification. Covered by `gateway/proxy` unit tests
and `tests/e2e`.
