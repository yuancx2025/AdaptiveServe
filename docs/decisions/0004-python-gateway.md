# 0004: Move the gateway from Go to Python (asyncio, uvicorn, httpx)

Status: accepted (Dec 6, 2026). Supersedes 0001.

## Context

The Week 1 Go gateway worked, but it put a second language and toolchain in a
project whose benchmarks, analysis and learning scripts are all Python, and
whose subject (vLLM) is Python too. Go was not installed on the dev machine.
0001 had already named Python + HTTPX as the fallback.

## Decision

Python ≥ 3.11 with `uvicorn[standard]` (uvloop, httptools) and `httpx`.

- The proxy is a plain ASGI callable with no framework (see 0002).
- Every Go timeout has a Python equivalent (see 0003).
- The 13 Go tests were ported to pytest over real sockets and are the
  acceptance check. The last Go version is kept as the tag `go-gateway-v0.1`.

## Consequences

Gains:
- One language across gateway, mock, benchmarks and analysis.
- No toolchain beyond uv.
- Routing state (Week 2+) needs no locks. One event loop means reading
  in-flight counts and reserving a slot is atomic if there is no `await` in
  between.

Costs, to keep in view and to measure:
1. **One core.** The whole gateway is one event loop in one process. It can't
   be scaled out with uvicorn workers, because the routing state lives in
   process memory. Per-chunk overhead is higher than Go's. Measure it with
   `deploy/slurm/gateway-overhead.sbatch` (it also samples gateway CPU %),
   and report it with the routing results.
2. **One blocking call stalls every stream.** A slow hook, sync file I/O, or
   hashing a long prompt on the loop stalls all streams at once. Tests run in
   asyncio debug mode and fail on any callback that holds the loop for more
   than 100 ms. Week 3 prefix hashing must stay cheap, or run in a thread.
3. **Cancellation needs care.** uvicorn's `send()` silently does nothing after
   a disconnect, so the proxy watches `receive()` for `http.disconnect`. Never
   swallow `CancelledError`. Release resources in `finally`.
4. **No slowloris guard.** uvicorn has no header-read timeout. That's
   acceptable on loopback inside a Slurm job; revisit before any exposed
   deployment.
5. **No static binary.** The cluster needs a Python env with uvicorn + httpx
   (`GATEWAY_PYTHON` in site.env).
