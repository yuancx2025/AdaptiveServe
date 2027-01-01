# Upstream failures and bad requests

If a worker fails before the client has been sent a status line (no connection, a broken one, or a `503`), a gateway with several workers tries the request once on another one. Without another worker, the client gets a `502`, or the worker's own `503`. A routed fleet with no eligible worker returns `503`. A worker that dies mid-stream leaves a truncated response. The gateway relays HTTP errors returned by a worker. It rejects request bodies over 8 MiB with `413` before forwarding them.

## Sub-features

- `crash-truncates` cuts the stream without `[DONE]` when the worker drops the connection mid-stream.
- `retried` answers a request from the other worker when the first one refuses the connection. The log shows both.
- `upstream-down` returns `502` when nothing listens at the worker address.
- `upstream-http-error` preserves a worker's HTTP `4xx` or `5xx` status and body, and classifies the outcome as `upstream_4xx` or `upstream_5xx`.
- `body-too-large` returns `413` for a body over 8 MiB.

## How to get to it (user POV)

- Stream from a worker that crashes partway through.
- Send any request while the worker is down.
- Send a request with a very large body.

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index. `$GW_DEAD` is the gateway whose worker address has no listener.

- **Worker crash.** Run `curl -sSN "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-fail-1' -H 'X-Mock-Fail-After: 3' -d '{"prompt":"x","max_tokens":8,"stream":true}'`. Exactly 3 events, no `data: [DONE]`, curl exit `18`. The gateway log has status `200`, `"outcome": "upstream_error"`, `"truncated": true`, and exactly one line for this ID (no retry). The mockworker log has `simulated crash` with `after_tokens: 3`.
- **Retried.** Use a gateway that probes once a minute, so that only requests can notice the dead worker: `"$PYTHON" -m gateway --listen 127.0.0.1:18099 --worker "mock-a=$MOCK" --worker "mock-b=$MOCK_B" --health-interval 60s 2>"$RUN_DIR/gateway-retry.log" & GW_RETRY_PID=$!`. Wait for `curl -sS 127.0.0.1:18099/readyz`, stop mock B with `verify.sh stop-mock "$RUN_DIR" b`, then send ten requests with `X-Request-ID: verify-retry-$i`, one after the other. All ten are `200` from `mock-a`. One log line has `"attempts": 2`, `"first_worker": "mock-b"`, `"worker": "mock-a"` and `"route_reason": "retry"`, the other nine `"attempts": 1`. `/debug/workers` shows `upstream_error` `1` on `mock-b`, which is `down`, and nothing in flight. Stop the gateway with `kill $GW_RETRY_PID` and start mock B again.
- **Not retried after the status line.** On `$GW_FLEET`, send a stream with `X-Mock-Fail-After: 3`. It is cut after 3 events, curl exits `18`, and its log line has `"attempts": 1` and `"truncated": true`. The `started` counters of the two mocks go up by 1 together.
- **Upstream down.** Run `curl -sS -D - -o /dev/null "$GW_DEAD/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-fail-2' -d '{"prompt":"x"}'`. Status `502 Bad Gateway`. `"$RUN_DIR/gateway-dead.log"` has `"outcome": "upstream_error"`, `"truncated": false`.
- **Relayed HTTP error.** Run `curl -sS -i "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-fail-http' -d '{'`. Expect the mock's `400` response with `invalid JSON body`. The gateway log records `upstream_4xx` and `"truncated": false`.
- **Body too large.** Run `head -c 9000000 /dev/zero | tr '\0' 'a' > "$RUN_DIR/big.txt"`, then `curl -sS -o /dev/null -w '%{http_code}\n' "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-fail-3' --data-binary @"$RUN_DIR/big.txt"`, then `rm "$RUN_DIR/big.txt"`. Prints `413`. The log has `"outcome": "bad_request"`, and the mockworker's `started` counter did not change.
- **Proof.** Save the client output, curl exit codes and log lines under `"$RUN_DIR/upstream-failures/"`. Don't keep the 9 MB file.

## Gotchas

- `X-Mock-Fail-After: 0` means never fail, not fail immediately. Use 1 or more.
- Upstream-down evidence is in `gateway-dead.log`, not `gateway.log`.
- The gateway also returns `408` when a client sends its body too slowly (more than 30 s). That path is not driven here because it takes 30 s; `make test` covers the rest of the error mapping.
