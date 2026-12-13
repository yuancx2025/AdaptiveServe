# 0003: Timeouts for a streaming proxy

Status: accepted (Dec 1, 2026); revised Dec 6, 2026 for the Python gateway (0004).
Verified by `tests/e2e`.

## Context

LLM responses stream for seconds to minutes. Whole-response timeouts are
wrong for streams. In the Go version, a 500 ms `WriteTimeout` killed a 2 s
stream at token 3. Python has the same traps under different names: httpx
defaults to a **5 s timeout on every operation**, which kills any stream whose
prefill takes longer.

## Decision

| Limit | Value | Python mechanism | Why |
|---|---|---|---|
| Whole-response write timeout | **none** | uvicorn has none; never add one | it would cut off long streams |
| httpx timeout | **always explicit** | `httpx.Timeout(connect=5, read=60, write=10, pool=5)` | httpx's default (5 s for everything) would cap prefill; httpx has no total timeout, which is what we want |
| Upstream idle timer | 60 s | httpx `read` timeout | applies to each socket read, so it restarts on the headers and on every chunk; catches a hung worker without capping long generations |
| Request cap | 10 min | `asyncio.timeout()` around the upstream exchange | bounds any single request |
| Per-write deadline | 10 s | `asyncio.timeout()` around each ASGI `send` | uvicorn's flow control makes `send` wait on a client that stops reading; the deadline stops a stalled client from pinning a worker slot |
| Body read | 30 s | `asyncio.timeout()` around reading the request body only | replaces Go's `ReadTimeout`; it doesn't apply once the body is read, so streams outlive it (tested with 300 ms) |
| Dial | 5 s | httpx `connect` timeout | fail fast on a dead worker |
| Header read (slowloris) | **none** | uvicorn has no equivalent of Go's `ReadHeaderTimeout` | known gap; acceptable on loopback inside a Slurm job |

Also required for streaming:
- `trust_env=False`, so the cluster's `HTTP(S)_PROXY` is ignored.
- httpx's default `Accept-Encoding` is removed, and responses are relayed with
  `aiter_raw()`, so SSE bytes are never compressed or decompressed.

## Consequences

After the status line is sent, a mid-stream failure can only truncate the
response. The proxy returns without the final body message, and uvicorn then
closes the socket. The client sees an incomplete chunked body *and* no
`data: [DONE]`. That is a stronger signal than the Go version's clean end of
stream. Retries are only allowed before the first byte (Week 5).

Client disconnects: uvicorn's `send()` silently does nothing once the client
is gone, so the proxy runs a watcher on `receive()` for `http.disconnect` and
cancels the upstream exchange when it fires. Closing the httpx response closes
the upstream connection, which is what tells the worker to stop. vLLM runs on
the same server stack (uvicorn), but this still needs checking on the cluster:
watch `vllm:num_requests_running` drop after a client aborts.

The relay and the watcher run in an `asyncio.TaskGroup`, which does not exit
until both have finished, even when the request task itself is cancelled.
So the upstream response is always closed before `stream_end` runs, and a
Week 2 reservation released there is released only after the worker is done
with the request. At shutdown, uvicorn cancels the streams still running after
its 30 s grace period, runs the lifespan shutdown and exits without waiting for
them; `Proxy.aclose()`, called from the lifespan shutdown, therefore waits for
them to end before closing the pool. Without that wait, a cut stream would
never log its `request finished` line (revised Dec 13, 2026).
