# Cost-aware routing

A gateway started with `--policy cost-aware --prefix-index-bytes N` sends each request to the worker with the least estimated work: the work it already has reserved, weighted by `--cost-queue-weight`, plus this prompt's prefill there after the part it probably has cached. A repeated long prefix stays on one worker while the load is low. A worker busy with long streams loses the next request even if it has the prefix cached, and a worker with many short streams can win over one with a single long stream. The request log shows each request's estimated prefill and output tokens and the winner's two score parts. `GET /debug/workers` shows the cost model and each worker's reserved work, which returns to 0 when its requests end.

## Sub-features

- `sticks-to-cache` sends repeats of a long prefix to the same worker (`"route_reason": "affinity"`) while its queue is short, and the repeats' first token is faster.
- `busy-cache-diverts` sends a request whose prefix is cached on a worker holding a long stream to the other worker (`"route_reason": "load"`).
- `work-not-count` sends the next request to the worker with more but shorter streams, where least-request would choose the one with fewer.
- `reserved-work` shows `reserved_prefill_tokens` and `reserved_decode_tokens` per worker in `/debug/workers` while requests run, back to 0 after every drive, including client cancels.
- `settings-shown` reports the cost model under `cost` in `/debug/workers` and in the gateway's `listening` log line.

## How to get to it (user POV)

- Start the gateway with `--policy cost-aware --prefix-index-bytes N` and two `--worker` flags. Optionally set `--cost-prefill-ms-per-token`, `--cost-decode-ms-per-token`, `--cost-queue-weight`, `--cost-bytes-per-token` and `--cost-default-output-tokens`. Send completions with `max_tokens`, read `X-Worker-ID`, the request log and `GET /debug/workers`.

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index. `$GW_COST` routes to `mock-a` and `mock-b` with cost-aware routing and the default cost model (queue weight 0.3, 4 bytes per token, 0.07256 ms per prefill token, 1.27 ms per output token). `curl -sS "$GW_COST/debug/workers"` shows both `up`, each with `0` reserved.
- A request with a 12 KB prefix (3,072 tokens at 4 bytes each): `body() { "$PYTHON" -c 'import json,sys; print(json.dumps({"prompt": sys.argv[1]*12288 + sys.argv[2], "max_tokens": int(sys.argv[3]), "stream": True}))' "$1" "$2" "$3"; }`. Use a repeated letter not used by an earlier drive in this run; examples use `z`, since the gateways share the mocks' caches.

- **Sticks to the cache.** Run `for i in 1 2 3 4; do body z "q00$i" 4 | curl -sSN -D - -o /dev/null -w 'total %{time_total}\n' "$GW_COST/v1/completions" -H 'Content-Type: application/json' -H "X-Request-ID: verify-cost-$i" -d @- | grep -iE '^x-worker-id|total'; done`. All four name the same worker. In `"$RUN_DIR/gateway-cost.log"`, the first has `"route_reason": "no_match"`, `"est_prefill_tokens": 3073` and `"cost_prefill"` about 223. The rest have `"affinity"`, `"est_prefill_tokens": 1` and a `ttfb_ms` about 240ms lower.
- **A busy cache diverts.** Hold a long stream with the same prefix: `body z long 1000 | curl -sSN -m 1.5 -D - -o /dev/null "$GW_COST/v1/completions" -H 'Content-Type: application/json' -H 'X-Request-ID: verify-cost-hold-1' -H 'X-Mock-TTFT-Ms: 800' -d @- &`. After `sleep 0.3`, `/debug/workers` shows the prefix's worker with `"reserved_decode_tokens": 1000`. Then `body z short 4 | curl ... -H 'X-Request-ID: verify-cost-5'` goes to the other worker with `"route_reason": "load"` and the full prefill (`"est_prefill_tokens": 3074`). After `wait`, the held stream logs `client_cancelled` (curl exit 28) and both workers show `0` reserved.
- **Work, not request count.** Hold one long stream, then three short ones, 0.15s apart: `hold() { curl -sSN -m 1.5 -o /dev/null "$GW_COST/v1/completions" -H 'Content-Type: application/json' -H "X-Request-ID: verify-cost-$1" -H 'X-Mock-TTFT-Ms: 800' -d "{\"prompt\":\"x\",\"max_tokens\":$2,\"stream\":true}" & sleep 0.15; }; hold long 2000; hold short-1 10; hold short-2 10; hold short-3 10`. `/debug/workers` shows one worker with `in_flight` 1 and `reserved_decode_tokens` 2000, the other with `in_flight` 3 and 30. A fifth request (`{"prompt":"x","max_tokens":10}`) goes to the worker with three. After `wait`, both show `0` reserved.
- **Settings shown.** `curl -sS "$GW_COST/debug/workers"` has a `cost` object with the five settings and no `affinity`. `$GW_FLEET` and `$GW_PREFIX` show `work_estimate` (bytes per token and default output) instead, and their request logs also carry `est_prefill_tokens` and `est_decode_tokens`.
- **Proof.** Save the headers, `/debug/workers` during and after each hold, and the matching log lines under `"$RUN_DIR/cost-routing/"`.

## Gotchas

- Reserved work is an estimate from bytes, not tokens: input tokens are prompt bytes divided by `--cost-bytes-per-token`, rounded up. The mocks count 4 bytes per token, so the default matches them. Real text needs a measured value.
- A request without `max_tokens`, or with a value that is not a positive integer, reserves `--cost-default-output-tokens` (256). Chat requests are not read: they reserve no prefill and the default output.
- Short prompts barely count. A 2 KB prompt saves about 37 ms of prefill, less than one queued request with 256 output tokens (0.3 × 325), so its repeat may already go to the idle worker. Use the 12 KB prefix above to see affinity.
- Equal scores go to the next worker in turn, so after a divert both workers have the prefix and its requests can alternate.
- Hold streams with `X-Mock-TTFT-Ms` below the 1s idle timeout and end them with `curl -m`. Letting a 1,000-token stream run would hit the 4s request cap.
- The mock's prefill cost (5ms per 64-token block) is close to the default 0.07256 ms per token, but its decode speed is not a GPU's. These drives show the routing decisions, not the latency a real replica would give.

### Optional P5 decision evidence

Start a disposable two-worker gateway with the prefix index and
`--benchmark-route-diagnostics`. For each request with its own
`X-Request-ID`, the existing terminal JSON log must have a bounded
`route_evidence` object: eligible candidate IDs, matched bytes, pre-pick
in-flight and reserved work, queue score, and same-state affinity-only,
gap-8 and least-request shadow choices. Compare with diagnostics disabled
using matched request sequences; chosen workers and reservation release must
be identical. Verify no prompt text or block keys are emitted, and logs join
exactly to client IDs. Record routing p99 with diagnostics enabled for 32 KiB
prompts; requirement <1 ms. No additional hot-path I/O or reservation after
the existing atomic pick. Shadow ranks are not alternate run trajectories.
