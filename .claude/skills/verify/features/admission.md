# Request limit

A gateway started with `--max-in-flight N` never gives a worker more than N requests at a time. A request goes where the policy wants it. If that worker is full, the least busy one takes it, but only while it holds fewer than half of N. Otherwise the client gets a `429` with `Retry-After: 1` at once, and nothing is reserved. Without the flag there is no limit.

## Sub-features

- `limited` keeps `in_flight` at or under N on every worker in `/debug/workers`.
- `rejected` answers `429` with `Retry-After` and `X-Request-ID`, and without `X-Worker-ID`. The log line has `"outcome": "rejected"` at level INFO and no `worker`.
- `spill` sends a request to a quiet worker when the one with its prefix is full, with `"route_reason": "spill"`.
- `counted` shows `max_in_flight` and `rejected` under `admission` in `/debug/workers`. `/metrics` counts the same requests as `adaptiveserve_requests_total{outcome="rejected"}`.
- `still-ready` keeps `/readyz` at `200` while every worker is full.

## How to get to it (user POV)

- Send more requests at once than the workers may hold to a gateway started with `--max-in-flight`.

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index. `$GW_LIMIT` allows 4 requests per worker and follows the cache whatever the load.
- No earlier drive on `$GW_LIMIT` in this run. The counts below start from 0.

- **One shared prefix, twelve requests.** Every request has the same 2 KB prompt and stays in prefill for 900ms:
  `P=$(printf 'x%.0s' $(seq 2048)); for i in $(seq 1 12); do curl -sSN -D "$RUN_DIR/adm-$i.h" -o /dev/null "$GW_LIMIT/v1/completions" -H 'Content-Type: application/json' -H "X-Request-ID: verify-adm-$i" -H 'X-Mock-TTFT-Ms: 900' -d "{\"prompt\":\"$P\",\"max_tokens\":2,\"stream\":true}" & sleep 0.03; done; curl -sS "$GW_LIMIT/debug/workers"; curl -sS -o /dev/null -w '%{http_code}\n' "$GW_LIMIT/readyz"; wait`.
  While they are open, both workers show `"in_flight": 4` and `/readyz` is `200`. The first four requests go to one worker, and the fifth to the other one with `"route_reason": "spill"`. Eight get `200` and four get `429` with `retry-after: 1`.
- **Room, but too busy.** Wait for the first drive to end. Hold four requests with a prompt of 2 KB of `y`, then two with 2 KB of `z`, all with `X-Mock-TTFT-Ms: 900`. The `z` requests are on the other worker, which holds 2 of 4. A fifth `y` request gets a `429`, although that worker has room.
- **Counted.** After both drives, `/debug/workers` shows `"admission": {"max_in_flight": 4, "rejected": 5}`, `0` in flight and `0` reserved tokens. `curl -sS "$GW_LIMIT/metrics" | grep 'outcome="rejected"' | grep -v ' 0$'` shows `5`. `gateway-limit.log` has five lines with `"outcome": "rejected"` and `"level": "INFO"`.
- **No limit by default.** `curl -sS "$GW_COST/debug/workers"` has no `admission`.
- **Proof.** Save the response headers, the `/debug/workers` outputs and the log lines under `"$RUN_DIR/admission/"`.

## Gotchas

- The limit is per worker. N counts the gateway's requests on one worker, not all of them together.
- The held requests end by themselves after about a second, because the idle timeout is 1s and their first token comes at 900ms. Send the requests of one drive quickly.
- A `429` can also end a retry: the worker that is left has no room.
