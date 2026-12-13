# Timeouts

The gateway never applies a whole-response timeout. A worker that goes silent for longer than the idle timeout is cut off. A worker that is slow but keeps sending survives any total length up to the request cap. Before the status line is sent, a timeout becomes a `504`; after it, the stream is truncated (docs/decisions/0003-streaming-timeouts.md).

## Sub-features

- `idle-silent` truncates a stream whose worker sends nothing for longer than the idle timeout.
- `idle-slow-alive` lets a stream whose total time exceeds the idle timeout finish, as long as each gap is shorter.
- `request-cap` truncates a stream that is still sending when the request cap expires.
- `timeout-504` returns `504` when the worker produces no response headers in time.

## How to get to it (user POV)

- Send a request to a worker that stalls, is slow, or produces a very long stream.

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index, with the default `IDLE_TIMEOUT=1s` and `REQUEST_TIMEOUT=4s` (check `doctor`'s `info` line). The timings below assume these values.

- **Silent worker.** Run `time curl -sSN "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-timeout-1' -H 'X-Mock-TTFT-Ms: 3000' -d '{"prompt":"x","max_tokens":4,"stream":true}'`. It ends after about 1.0 s with curl exit `18` and no events. The gateway log has status `200`, `"outcome": "upstream_idle_timeout"`, `"truncated": true`. The mockworker log has `cancelled during prefill`.
- **Slow but alive.** Run `time curl -sSN "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-timeout-2' -H 'X-Mock-ITL-Ms: 600' -d '{"prompt":"x","max_tokens":5,"stream":true}'`. It takes about 2.5 s, which is longer than the idle timeout, receives all 5 events and ends with `data: [DONE]`. The log has `"outcome": "ok"`.
- **Request cap.** Run `time curl -sSN "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-timeout-3' -H 'X-Mock-ITL-Ms: 500' -d '{"prompt":"x","max_tokens":12,"stream":true}'`. It is cut at about 4.0 s with curl exit `18`, about 8 of 12 events and no `[DONE]`. The log has `"outcome": "request_timeout"`, `"truncated": true`, `duration_ms` ≈ 4000.
- **504 before headers.** Run `time curl -sS -w ' [%{http_code}]\n' "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-timeout-4' -H 'X-Mock-TTFT-Ms: 6000' -d '{"prompt":"x","max_tokens":1}'`. It prints `Gateway Timeout [504]` after about 1.0 s. The log has status `504`, `"outcome": "upstream_idle_timeout"`, `"truncated": false`.
- **Proof.** Save each command with its `time` output, curl exit code and log line under `"$RUN_DIR/timeouts/"`.

## Gotchas

- The non-streaming 504 comes from the idle timer, not the request cap, because waiting for response headers counts as idle time. Only the `request-cap` drive proves the cap.
- The streaming silent-worker case is a `200` followed by truncation, not a `504`: the gateway sends the status line before the first token on purpose.
- Timings scale with the launch settings. If you relaunch with different `VERIFY_*` values, recompute the expected times before judging a result.
