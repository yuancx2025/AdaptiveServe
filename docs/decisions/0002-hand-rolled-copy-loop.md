# 0002: Hand-rolled copy loop instead of a proxy library or framework

Status: accepted (Dec 1, 2026); revised Dec 6, 2026 for the Python gateway (0004).

## Context

Off-the-shelf proxies stream well but hide the moments later weeks need to
act on. That was Go's `httputil.ReverseProxy`; in Python it would be a
framework's streaming response or a proxy middleware.

## Decision

Write the proxy loop directly as a plain ASGI callable (`gateway/proxy.py`),
with no FastAPI or Starlette, exposing hooks at:

| Hook | Used for |
|---|---|
| `worker_picked` | in-flight reservation (Week 2), prefix index update (Week 3) |
| `first_byte` | gateway-side TTFT; the point after which retry is no longer safe (Week 5) |
| `stream_end` | release the reservation on every path; latency metrics (Week 6) |
| `failure` | worker health and error counters (Weeks 2 and 5) |

Hooks are synchronous and run on the event loop. They must be fast and never
block or do I/O, because a slow hook stalls every stream.

The request body is read into memory (with an 8 MiB cap) so Week 3 can hash
the prompt prefix and Week 5 can resend it to another worker before the first byte.

## Consequences

About 400 lines we own and must test: hop-by-hop headers, httpx's default
headers, flushing, the disconnect watcher, and error classification. Covered
by `tests/unit/test_proxy.py` and `tests/e2e/`.
