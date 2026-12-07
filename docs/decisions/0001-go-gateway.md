# 0001: Write the gateway in Go, with Python as the tested fallback

Status: superseded by 0004 (Dec 6, 2026). Accepted Dec 1, 2026; the Go version is tagged `go-gateway-v0.1`.

## Context

The gateway holds one long-lived streaming connection per request and, from
Week 2, shared routing state (in-flight counts, health, prefix index) read and
written by every request.

## Decision

Go, standard library `net/http`.

- One goroutine per stream is cheap; no event-loop discipline is needed.
- `context` cancellation is built into `net/http`, so a client disconnect can
  cancel the upstream request with no extra plumbing.
- No GIL: shared routing state is protected by ordinary mutexes and atomics.
- A single static binary (`make build-linux`) is easy to run inside a Slurm job.
- The ecosystem points the same way: the llm-d inference scheduler is Go.

## Fallback

If streaming or cancellation still doesn't work after two working sessions,
switch to Python FastAPI + HTTPX (from the Week 1 plan).

## Consequences

Two languages in the repo: Go for anything in the request path, Python for
offline analysis only.
