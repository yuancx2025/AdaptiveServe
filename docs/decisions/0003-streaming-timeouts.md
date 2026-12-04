# 0003: Timeouts for a streaming proxy

Status: accepted (Dec 1, 2026; verified by experiment and by tests/e2e)

## Context

LLM responses stream for seconds to minutes. Go's convenient timeouts cover
the *whole* response, which is wrong for streams.

## Decision

| Setting | Value | Why |
|---|---|---|
| `Server.WriteTimeout` | **0** | a 500 ms value killed a 2 s stream at token 3 |
| `http.Client.Timeout` | **0** | would cap the whole streamed body |
| `Server.ReadHeaderTimeout` | 10 s | slowloris protection |
| `Server.ReadTimeout` | 30 s | safe: net/http clears the read deadline once the body is read (tested: an 800 ms stream outlives a 300 ms ReadTimeout) |
| Request context cap | 10 min | bounds any single request |
| Upstream idle timer | 60 s, reset on headers and every chunk | catches a hung worker without capping long generations |
| Per-write deadline | 10 s via `ResponseController.SetWriteDeadline` | a stalled client can't pin a goroutine and a worker slot |
| Dial timeout | 5 s | fail fast on a dead worker |

## Consequences

After the 200 status line is sent, a mid-stream failure can only truncate the
response. Clients detect it by the missing `data: [DONE]`. Retries are only
allowed before the first byte (Week 5).

A side finding from writing the tests: a Go server only notices a closed
client connection after the request body has been fully read, so the upstream
handler's context isn't cancelled until then. vLLM (Python, uvicorn) detects
disconnects differently. Verify cancellation reaches vLLM on the cluster, for
example by watching `vllm:num_requests_running` drop after a client aborts.
