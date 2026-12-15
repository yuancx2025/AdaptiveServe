# Client cancellation

When a client disconnects in the middle of a stream, the gateway cancels the upstream request, so the worker stops generating tokens nobody will read. On a real GPU this frees the capacity immediately.

## Sub-features

- `cancel-decode` stops the worker during token generation.
- `cancel-prefill` stops the worker before its first token.
- `cancel-one-of-two` releases the disconnected stream while another routed stream finishes.

## How to get to it (user POV)

- Close the connection while a stream is in progress (a client timeout, Ctrl-C, a closed browser tab).

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index.
- Read and save `verify.sh metrics "$RUN_DIR"` first. Note `cancelled`.

- **Cancel during decode.** Run `curl -sSN --max-time 0.5 "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-cancel-1' -H 'X-Mock-ITL-Ms: 200' -d '{"prompt":"x","max_tokens":50,"stream":true}'`. curl exits `28` after about 0.5 s with a few events received. Wait 0.5 s, then rerun metrics: `cancelled` went up by 1 and `completed` did not. The mockworker log has `cancelled during decode` for `verify-cancel-1` with `tokens_sent` well below 50. The gateway log has `"outcome": "client_cancelled"`, `"truncated": true`.
- **Cancel during prefill.** Run `curl -sSN --max-time 0.5 "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-cancel-2' -H 'X-Mock-TTFT-Ms: 3000' -d '{"prompt":"x","max_tokens":4,"stream":true}'`. Same checks, except the mockworker log says `cancelled during prefill`.
- **Cancel one of two.** On `$GW_FLEET`, start the decode cancellation request above with ID `verify-cancel-fleet-1` and hold it open for 1 s. While it is open, start a second streaming request with `max_tokens` 40 and ID `verify-cancel-fleet-2`. Check that the two responses name different workers. The dropped stream records `client_cancelled`; the surviving stream ends with `[DONE]`. `/debug/workers` returns to zero in flight on both workers.
- **Proof.** Save the metrics before and after, curl's exit code, and both log lines under `"$RUN_DIR/client-cancel/"`.

## Gotchas

- The upstream side is the proof. A `client_cancelled` gateway line alone does not show the worker stopped; the mockworker's `cancelled` counter and log line do.
- Keep `--max-time` (0.5 s) well below the default idle timeout (1 s). Otherwise the idle timer can fire first and the outcome becomes `upstream_idle_timeout`.
- Counters are cumulative for the life of the stack. Compare before and after; don't assert absolute values.
