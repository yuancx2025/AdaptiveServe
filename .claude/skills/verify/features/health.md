# Worker health and readiness

A gateway started with `--worker` flags probes each worker's `/health` concurrently, pausing for the configured interval after each round. A worker that fails a set number of probes in a row (2 by default) gets no new requests until it passes one again; requests it was already serving are not touched. If a request finds nothing listening at a worker, that worker is taken out at once, without waiting for the probes. `GET /readyz` answers `200` while at least one worker is up and `503` when none is. `GET /healthz` stays `200` whenever the gateway process itself is running. With no worker up, `/v1/*` requests get `503`. Every health change is logged as `worker health changed`.

## Sub-features

- `ready` answers `/readyz` with `200` after at least one first probe succeeds before the gateway takes traffic.
- `exclusion` stops sending new requests to a worker that stopped answering, after the failure threshold.
- `refused` takes a worker out on the first request whose connection it refuses, with reason `refused` in the log.
- `recovery` sends requests to that worker again after one good probe.
- `all-down` returns `503` on `/readyz` and on `/v1/*` when no worker is up, while `/healthz` stays `200`.
- `health-logged` writes one `worker health changed` line per change, with the worker, `from`, `to` and the probe's failure reason.

- `last_probe_at` and `last_transition_at` in `/debug/workers` are Unix timestamps in seconds. A probe always updates the first. The second changes when health changes. A worker starts with both fields set to `null`.

## How to get to it (user POV)

- Stop and restart a worker behind a gateway started with `--worker` flags, and watch `/readyz`, `/debug/workers`, `X-Worker-ID` and the gateway log.

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index. `$GW_FLEET` probes every 200ms with a 200ms timeout and a threshold of 2, so a change shows within about a second.

- **Ready.** Run `curl -sS -o /dev/null -w '%{http_code}\n' "$GW_FLEET/readyz"`. Prints `200`.
- **Exclusion.** Run `.claude/skills/verify/scripts/verify.sh stop-mock "$RUN_DIR" b`, wait 1 s, then `curl -sS "$GW_FLEET/debug/workers"`: `mock-b` has `"health": "down"`. Then run `for i in 1 2 3 4; do curl -sS -D - -o /dev/null "$GW_FLEET/v1/completions" -H 'Content-Type: application/json' -H "X-Request-ID: verify-health-$i" -d '{"prompt":"x","max_tokens":2}' | grep -iE '^(HTTP|x-worker-id)'; done`. Every response is `200` from `mock-a`. `"$RUN_DIR/gateway-fleet.log"` has a `worker health changed` line with `"worker": "mock-b"`, `"from": "up"`, `"to": "down"` and as `reason` a connection error or `refused`.
- **Refused.** The probes and the first request race for the mark-down on `$GW_FLEET`, so start a gateway that probes only once a minute: `"$PYTHON" -m gateway --listen 127.0.0.1:18099 --worker "mock-a=$MOCK" --worker "mock-b=$MOCK_B" --health-interval 60s 2>"$RUN_DIR/gateway-refused.log" & GW_REFUSED_PID=$!`, wait for `curl -sS 127.0.0.1:18099/readyz` to succeed, then stop mock B. Send ten requests one after the other. All ten are answered by `mock-a`, because the one that meets the dead worker is retried ([upstream failures](./upstream-failures.md)). `gateway-refused.log` has one `worker health changed` line for `mock-b` with `"to": "down"` and `"reason": "refused"`. Stop it with `kill $GW_REFUSED_PID`.
- **Recovery.** Run `.claude/skills/verify/scripts/verify.sh start-mock "$RUN_DIR" b`, wait 1 s, and repeat the four requests with new IDs. `mock-b` is `up` again in `/debug/workers` and serves some of them. The log has a `down` to `up` line for `mock-b`.
- **All down.** Run `.claude/skills/verify/scripts/verify.sh stop-mock "$RUN_DIR" a` and repeat for `b`. Wait for `/debug/workers` to show both down. `/readyz` returns `503` and `/healthz` returns `200`. A completion tagged `verify-health-down` returns `503`, with `outcome: no_worker` in the log. Restart both mocks with the harness's `start-mock` subcommand and check that `/readyz` returns `200` again.
- **Proof.** Save each status, the `/debug/workers` outputs and the `worker health changed` lines under `"$RUN_DIR/health/"`. Each `/debug/workers` output must show `in_flight` `0` for both workers.

## Gotchas

- Stopping mock A also breaks `$GW`, which routes only to it. Run the all-down drive last, or restart mock A before driving other features.
- `doctor` reports `FAIL` while a mock is stopped. That is expected inside this recipe; restart the mock before running doctor.
- For a worker already marked up, a single failure logs `worker probe failed`. The default threshold takes that worker out after two failures in a row. The first startup probe sets the initial health state.
