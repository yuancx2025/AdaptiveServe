# Worker health and readiness

A gateway started with `--worker` flags probes each worker's `/health` concurrently, pausing for the configured interval after each round. A worker that fails a set number of probes in a row (2 by default) gets no new requests until it passes one again; requests it was already serving are not touched. `GET /readyz` answers `200` while at least one worker is up and `503` when none is. `GET /healthz` stays `200` whenever the gateway process itself is running. With no worker up, `/v1/*` requests get `503`. Every health change is logged as `worker health changed`.

## Sub-features

- `ready` answers `/readyz` with `200` right after startup, because the first probe runs before the gateway takes traffic.
- `exclusion` stops sending new requests to a worker that stopped answering, after the failure threshold.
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
- **Exclusion.** Run `.claude/skills/verify/scripts/verify.sh stop-mock "$RUN_DIR" b`, wait 1 s, then `curl -sS "$GW_FLEET/debug/workers"`: `mock-b` has `"health": "down"`. Then run `for i in 1 2 3 4; do curl -sS -D - -o /dev/null "$GW_FLEET/v1/completions" -H 'Content-Type: application/json' -H "X-Request-ID: verify-health-$i" -d '{"prompt":"x","max_tokens":2}' | grep -iE '^(HTTP|x-worker-id)'; done`. Every response is `200` from `mock-a`. `"$RUN_DIR/gateway-fleet.log"` has a `worker health changed` line with `"worker": "mock-b"`, `"from": "up"`, `"to": "down"` and a connection-error `reason`.
- **Recovery.** Run `.claude/skills/verify/scripts/verify.sh start-mock "$RUN_DIR" b`, wait 1 s, and repeat the four requests with new IDs. `mock-b` is `up` again in `/debug/workers` and serves some of them. The log has a `down` to `up` line for `mock-b`.
- **All down.** Run `stop-mock "$RUN_DIR" a` and `stop-mock "$RUN_DIR" b`, wait 1 s. `curl -sS -o /dev/null -w '%{http_code}\n' "$GW_FLEET/readyz"` prints `503`; `$GW_FLEET/healthz` prints `200`; `curl -sS -D - "$GW_FLEET/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-health-down' -d '{"prompt":"x"}'` gets `503 Service Unavailable` with no `x-worker-id`, and its log line has `"outcome": "no_worker"` and no `worker`. Then run `start-mock "$RUN_DIR" a` and `start-mock "$RUN_DIR" b`, and check that `/readyz` is `200` again.
- **Proof.** Save each status, the `/debug/workers` outputs and the `worker health changed` lines under `"$RUN_DIR/health/"`. Each `/debug/workers` output must show `in_flight` `0` for both workers.

## Gotchas

- Stopping mock A also breaks `$GW`, which routes only to it. Run the all-down drive last, or restart mock A before driving other features.
- `doctor` reports `FAIL` while a mock is stopped. That is expected inside this recipe; restart the mock before running doctor.
- A probe that fails once (for example under heavy load) is logged as `worker probe failed` and does not take the worker out. It takes two in a row.
