# Prefix-aware routing

A gateway started with `--policy prefix-aware --prefix-index-bytes N` sends a `/v1/completions` request to the worker that probably has the beginning of its prompt cached, so the first token comes sooner. It falls back to least-request when no worker has enough of the prefix, or when the worker that has it is too busy. The request log says which of the three happened, and `GET /debug/workers` totals the prompt bytes the gateway expected to be cached.

## Sub-features

- `returns-to-cache` sends repeats of a long prefix to the same worker (`"route_reason": "affinity"`), and the repeat's first token is faster.
- `new-prefix` goes to the least busy worker (`"route_reason": "no_match"`).
- `spills-over` sends a hot prefix to the other worker once the load gap is reached (`"route_reason": "load"`).
- `forgets-restarted-worker` stops following a prefix to a worker that went away and came back.
- `predicted-vs-counted` shows the same cached share in `/debug/workers` and in the worker's own counters.

## How to get to it (user POV)

- Start the gateway with `--policy prefix-aware` and `--prefix-index-bytes` set to about four times a replica's KV cache size in tokens, send completions that share a long beginning, and read `X-Worker-ID`.

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index. `$GW_PREFIX` routes to `mock-a` and `mock-b` with a load gap of 3.
- A request file with a 10 KB prefix: `body() { "$PYTHON" -c 'import json,sys; print(json.dumps({"prompt": sys.argv[1]*10000 + sys.argv[2], "max_tokens": 2, "stream": True}))' "$1" "$2"; }`. Use a letter not used before in this run for a new prefix.

- **Returns to the cache.** Run `for i in 1 2 3 4; do body p "q$i" | curl -sSN -D - -o /dev/null -w 'total %{time_total}\n' "$GW_PREFIX/v1/completions" -H 'Content-Type: application/json' -H "X-Request-ID: verify-prefix-$i" -d @- | grep -iE '^x-worker-id|total'; done`. All four name the same worker. The first takes about 200ms longer than the rest. In `"$RUN_DIR/gateway-prefix.log"`, the first has `"route_reason": "no_match"` and the others `"affinity"` with `"prefix_matched_bytes": 9984`.
- **Predicted equals counted.** Before sending anything else, compare `curl -sS "$GW_PREFIX/debug/workers"` with `verify.sh metrics "$RUN_DIR" a` (or `b`, whichever served them). That worker's `matched_bytes` is four times `vllm:prefix_cache_hits_total`.
- **New prefix.** Send `body n x`. It goes to the other worker with `"route_reason": "no_match"`.
- **Spills over.** Hold six streams on one new prefix: `for i in $(seq 1 6); do body h "$i" | curl -sSN "$GW_PREFIX/v1/completions" -H 'Content-Type: application/json' -H "X-Request-ID: verify-prefix-hot-$i" -H 'X-Mock-TTFT-Ms: 600' -d @- >/dev/null & done; wait`. The log shows one `no_match`, at least one `load`, and both workers used.
- **Forgets a restarted worker.** Stop the worker that served `p` with `verify.sh stop-mock`, wait until `/debug/workers` says `down`, start it with `verify.sh start-mock`, source `state.env` again and wait for `up`. The next `body p again` has `"route_reason": "no_match"`.
- **Proof.** Save the headers, timings, `/debug/workers` and metrics output, and the matching log lines under `"$RUN_DIR/prefix-routing/"`.

## Gotchas

- The mocks' caches are shared with `$GW` and `$GW_FLEET`, and each gateway only knows about its own requests. Compare predicted with counted hits before driving the other gateways, or the counters include their traffic.
- Shared beginnings under 1024 bytes are ignored on purpose. The last partial 256-byte block never counts as a match.
- Chat requests are not indexed. They always log `no_match` and `"prompt_bytes": 0`.
- Equal matches go to the less busy worker, so once both workers have a prefix its requests can alternate.
- curl's `time_starttransfer` is the status line, which the mock sends before prefill. Read `total`, or `ttfb_ms` in the gateway log.
- The mock's cache is a model of vLLM's. Agreement here says the index works, not that it predicts a real engine.
