# Upstream failures and bad requests

Failures map to a clear client-visible result. A worker that dies mid-stream truncates the stream; the gateway never retries or restarts a stream that has sent bytes. A worker that cannot be reached is a `502`. A request body over 8 MiB is a `413` and never reaches the worker.

## Sub-features

- `crash-truncates` cuts the stream without `[DONE]` when the worker drops the connection mid-stream.
- `upstream-down` returns `502` when nothing listens at the worker address.
- `body-too-large` returns `413` for a body over 8 MiB.

## How to get to it (user POV)

- Stream from a worker that crashes partway through.
- Send any request while the worker is down.
- Send a request with a very large body.

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index. `$GW_DEAD` is the gateway whose worker address has no listener.

- **Worker crash.** Run `curl -sSN "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-fail-1' -H 'X-Mock-Fail-After: 3' -d '{"prompt":"x","max_tokens":8,"stream":true}'`. Exactly 3 events, no `data: [DONE]`, curl exit `18`. The gateway log has status `200`, `"outcome": "upstream_error"`, `"truncated": true`, and exactly one line for this ID (no retry). The mockworker log has `simulated crash` with `after_tokens: 3`.
- **Upstream down.** Run `curl -sS -D - -o /dev/null "$GW_DEAD/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-fail-2' -d '{"prompt":"x"}'`. Status `502 Bad Gateway`. `"$RUN_DIR/gateway-dead.log"` has `"outcome": "upstream_error"`, `"truncated": false`.
- **Body too large.** Run `head -c 9000000 /dev/zero | tr '\0' 'a' > "$RUN_DIR/big.txt"`, then `curl -sS -o /dev/null -w '%{http_code}\n' "$GW/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-fail-3' --data-binary @"$RUN_DIR/big.txt"`, then `rm "$RUN_DIR/big.txt"`. Prints `413`. The log has `"outcome": "bad_request"`, and the mockworker's `started` counter did not change.
- **Proof.** Save the client output, curl exit codes and log lines under `"$RUN_DIR/upstream-failures/"`. Don't keep the 9 MB file.

## Gotchas

- `X-Mock-Fail-After: 0` means never fail, not fail immediately. Use 1 or more.
- Upstream-down evidence is in `gateway-dead.log`, not `gateway.log`.
- The gateway also returns `408` when a client sends its body too slowly (more than 30 s). That path is not driven here because it takes 30 s; `make test` covers the rest of the error mapping.
