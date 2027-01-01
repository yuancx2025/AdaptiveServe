# Routing across workers

A gateway started with several `--worker` flags spreads requests over them. A proxied response's `X-Worker-ID` names the worker that served it. With `--policy least-request`, a new request goes to the worker with the fewest requests in flight, and idle workers take turns. `GET /debug/workers` shows the policy and, per worker, its health, requests in flight, the estimated work they reserved, and finished requests by outcome. The gateway releases a reservation before the final body message on normal completion and during cleanup on interrupted requests. The request log includes the configured `policy`, including when no worker is available.

## Sub-features

- `in_flight_at_selection` is the chosen worker's count just before this request reserves a slot. `routing_duration_ms` measures the synchronous picker call, including the reservation, when selection is attempted.
- `routed_at` and `released_at` are when the worker was picked and when its slot was freed, in Unix seconds from one clock, so `routed_at <= released_at`. After a retry they are the second attempt's. A line without `worker` has neither, even if `first_worker` says that one was tried.
- `worker-id-per-request` names the serving worker (`mock-a` or `mock-b`) in `X-Worker-ID`.
- `idle-turns` alternates workers for requests sent one at a time.
- `burst-balance` splits requests that are open at the same time evenly.
- `faster-gets-more` sends more requests to the faster worker under sustained concurrent load.
- `debug-workers` reports the policy, the work-estimate settings (`work_estimate`), and per-worker `health`, `in_flight`, `reserved_prefill_tokens`, `reserved_decode_tokens`, `transitions` and `outcomes`, with `in_flight` and both reserved counts back to 0 after every drive.
- `work-estimate` logs `est_prefill_tokens` (prompt bytes divided by the bytes-per-token setting, rounded up) and `est_decode_tokens` (`max_tokens`, or 256) on every routed request.

## How to get to it (user POV)

- Send requests to a gateway started with two `--worker` flags, read `X-Worker-ID` on each response, and read `GET /debug/workers`.

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index. `$GW_FLEET` routes to `mock-a` (`$MOCK`, TTFT 50ms, ITL 10ms) and `mock-b` (`$MOCK_B`, TTFT 100ms, ITL 30ms) with least-request.
- Both workers up: `curl -sS "$GW_FLEET/debug/workers"` shows `"health": "up"` twice.

- **Idle workers take turns.** Run `for i in 1 2 3 4; do curl -sS -D - -o /dev/null "$GW_FLEET/v1/completions" -H 'Content-Type: application/json' -H "X-Request-ID: verify-routing-$i" -d '{"prompt":"x","max_tokens":2}' | grep -i '^x-worker-id'; done`. The four headers alternate between `mock-a` and `mock-b`. `"$RUN_DIR/gateway-fleet.log"` has four `request finished` lines with `"outcome": "ok"` and the same `worker` values and `"policy": "least-request"`.
- **Burst balance.** Start ten streams held in prefill: `for i in $(seq 1 10); do curl -sSN "$GW_FLEET/v1/completions" -H 'Content-Type: application/json' -H "X-Request-ID: verify-routing-burst-$i" -H 'X-Mock-TTFT-Ms: 800' -d '{"prompt":"x","max_tokens":2,"stream":true}' >/dev/null & done; sleep 0.3; curl -sS "$GW_FLEET/debug/workers"; wait`. While they are open, `in_flight` is `5` and `reserved_decode_tokens` is `10` for each worker. After `wait`, run `curl -sS "$GW_FLEET/debug/workers"` again: `in_flight`, `reserved_prefill_tokens` and `reserved_decode_tokens` are `0` for both.
- **Faster worker gets more.** Run `seq 1 40 | xargs -P 8 -I{} curl -sS -D - -o /dev/null "$GW_FLEET/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-routing-load-{}' -d '{"prompt":"x","max_tokens":20}' | grep -i '^x-worker-id' | sort | uniq -c`. All 40 succeed, and `mock-a` (the faster one) has clearly more than `mock-b`.
- **Work estimate.** Send `-d '{"prompt":"hello there","max_tokens":5}'` with `X-Request-ID: verify-routing-work-1`. Its log line has `"est_prefill_tokens": 3` (11 bytes at 4 per token) and `"est_decode_tokens": 5`.
- **Debug snapshot.** After the drives, `curl -sS "$GW_FLEET/debug/workers"` shows `"policy": "least-request"`, a `work_estimate` object, `in_flight` and both reserved counts `0` for each worker, and `outcomes.ok` totals that match the requests sent above.
- **Proof.** Save the header lists, the counts, each `/debug/workers` output and the matching log lines under `"$RUN_DIR/routing/"`.

## Gotchas

- The launched fleet uses least-request. Round robin's strict a, b, a, b order is covered by `make test`; to drive it, start a separate gateway with `--policy round-robin`.
- In the burst test, the five request logs per worker record pre-reservation counts 0 through 4. A request that finds no healthy worker still has a routing duration. Static mode has no tracked count, and a request rejected before routing has neither field.
- `/debug/workers` and `/readyz` exist only on a gateway started with `--worker`. On `$GW` and `$GW_DEAD` (started with `--upstream`) they return `404`.
- Outcome totals in `/debug/workers` update during cleanup and count every finished request since launch. Compare snapshots before and after a drive. A slot can be released before its outcome is counted.
- Hold streams open with `X-Mock-TTFT-Ms` below the 1s idle timeout. A longer silence is cut off by the idle timer (`upstream_idle_timeout`, curl exit 18), which is the timeouts feature, not this one.
- `GET /v1/models` through the gateway is routed like any other `/v1/*` request and counts in `outcomes` too.
