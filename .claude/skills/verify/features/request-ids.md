# Request IDs

The gateway keeps a valid client-supplied `X-Request-ID` or generates one. It echoes the ID in the response, forwards it when a request reaches a worker, and writes it to the gateway log. Worker responses include `X-Worker-ID`. Logs omit the request and response bodies.

## Sub-features

- `id-kept` echoes a valid client `X-Request-ID` unchanged.
- `id-replaced` replaces an invalid one (spaces, non-printable characters, over 128 bytes) with a generated hex ID.
- `id-forwarded` passes the same ID to the worker.
- `worker-id` adds `X-Worker-ID` to worker responses. It names the configured `--worker-id` on a static gateway or the selected worker on `$GW_FLEET`.
- `no-body-logs` keeps prompt and completion text out of the logs.

## How to get to it (user POV)

- Send any `/v1/*` request with or without an `X-Request-ID` header, then look at the response headers and the logs.

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index.

- **Kept and forwarded.** Run `curl -sS -D - -o /dev/null "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-id-1' -d '{"prompt":"verify-secret-prompt","max_tokens":1}'`. Response headers include `x-request-id: verify-id-1` and `x-worker-id: worker-0`. `"$RUN_DIR/gateway.log"` has a `request finished` line with `"request_id": "verify-id-1"`. To see the worker side, run `curl -sSN "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-id-2' -H 'X-Mock-Fail-After: 1' -d '{"prompt":"x","max_tokens":4,"stream":true}'`. The mockworker log's `simulated crash` line carries `"request_id": "verify-id-2"`.
- **Routed worker ID.** Run `curl -sS -D - -o /dev/null "$GW_FLEET/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-id-3' -d '{"prompt":"x","max_tokens":1}'`. Response headers include `x-request-id: verify-id-3` and an `x-worker-id` of `mock-a` or `mock-b`. `"$RUN_DIR/gateway-fleet.log"` has a `request finished` line with `"request_id": "verify-id-3"` and the same `worker`.
- **Replaced.** Run `curl -sS -D - -o /dev/null "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: has space' -d '{"prompt":"x","max_tokens":1}'`. The echoed `x-request-id` is a 24-character hex string, not `has space`.
- **No bodies in logs.** Run `grep -c verify-secret-prompt "$RUN_DIR"/*.log`. Every count is `0`, and grep exits 1 when it finds no match.
- **Proof.** Save the response headers and the grep result under `"$RUN_DIR/request-ids/"`.

## Gotchas

- The mockworker only logs requests that end unusually (cancel, crash). A successful request leaves no mockworker line, so use a crash drive to see the forwarded ID on the worker side.
- The gateway uses its own request and worker IDs even if the worker sent its own ID headers.
