# Prefix routing

A gateway started with `--policy prefix-aware --prefix-index-bytes N` sends a `/v1/completions` request to the worker that probably has the beginning of its prompt cached, so the first token comes sooner. It falls back to least-request when no worker has enough of the prefix, or when the worker that has it is too busy. The request log says which of the three happened, and `GET /debug/workers` totals the prompt bytes the gateway expected to be cached.

`--policy prefix-hash` picks a fixed healthy worker for a long enough prefix. Short prompts and request shapes the policy cannot read use least-request.

## Sub-features

- `returns-to-cache` sends repeats of a long prefix to the same worker (`"route_reason": "affinity"`), and the repeat's first token is faster.
- `new-prefix` goes to the least busy worker (`"route_reason": "no_match"`).
- `spills-over` sends a hot prefix to the other worker once the load gap is reached (`"route_reason": "load"`).
- `forgets-restarted-worker` stops following a prefix to a worker that went away and came back.
- `predicted-vs-counted` shows the same cached share in `/debug/workers` and in the mock worker's counters for the 10,000-byte shared prefix plus distinct four-byte suffix used in the recipe below (multiples of four alone are insufficient: the mock excludes a final prompt token from cache hits).
- `speculation-setting` changes how long a prompt is assumed to be cached. With `--index-speculation in-flight`, a prefix is followed only while a request with it runs, and `indexed_blocks` returns to 0. With `none` it is never followed.
- `hash-affinity` sends requests sharing an eligible prefix to the same healthy worker even as its in-flight count grows.
- `hash-and-lru-equivalence` is covered by the bitwise reference-hash and per-operation LRU tests in `tests/unit/test_kvindex.py` and the paired CPU comparison in `scripts/week4_kvindex_compare.py`. These prove the optimized path preserves keys, cache order, match accounting, route choices and reservations; timing here is diagnostic, not the live HTTP latency gate.

## How to get to it (user POV)

- Start the gateway with `--policy prefix-aware` or `--policy prefix-hash`. Set `--prefix-index-bytes` to a mock replica's KV cache size in tokens times 4, the mock's bytes per token, send completions that share a long beginning, and read `X-Worker-ID`.

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index. `$GW_PREFIX` routes to `mock-a` and `mock-b` with a load gap of 3.
- A request file with a 10 KB prefix: `body() { "$PYTHON" -c 'import json,sys; print(json.dumps({"prompt": sys.argv[1]*10000 + sys.argv[2], "max_tokens": 2, "stream": True}))' "$1" "$2"; }`. Use a letter not used before in this run for a new prefix.

- **Returns to the cache.** Run `for i in 1 2 3 4; do body p "q00$i" | curl -sSN -D - -o /dev/null -w 'total %{time_total}\n' "$GW_PREFIX/v1/completions" -H 'Content-Type: application/json' -H "X-Request-ID: verify-prefix-$i" -d @- | grep -iE '^x-worker-id|total'; done`. All four name the same worker. The first takes about 200ms longer than the rest. In `"$RUN_DIR/gateway-prefix.log"`, the first has `"route_reason": "no_match"` and the others `"affinity"` with `"prefix_matched_bytes": 9984`.
- **Predicted equals counted.** Save `$GW_PREFIX/debug/workers` and `verify.sh metrics "$RUN_DIR" a` and `b` before and after the four requests. On the serving worker, the increase in `matched_bytes` equals four times the increase in `vllm:prefix_cache_hits_total`. The increase in `prompt_bytes` likewise equals four times the increase in `vllm:prefix_cache_queries_total`.
- **New prefix.** Send `body n x`. It goes to the other worker with `"route_reason": "no_match"`.
- **Spills over.** Hold six streams on one new prefix: `for i in $(seq 1 6); do body h "$i" | curl -sSN "$GW_PREFIX/v1/completions" -H 'Content-Type: application/json' -H "X-Request-ID: verify-prefix-hot-$i" -H 'X-Mock-TTFT-Ms: 600' -d @- >/dev/null & done; wait`. The log shows one `no_match`, at least one `load`, and both workers used.
- **Forgets a restarted worker.** Stop the worker that served `p` with `verify.sh stop-mock`, wait until `/debug/workers` says `down`, start it with `verify.sh start-mock`, source `state.env` again and wait for `up`. The next `body p again` has `"route_reason": "no_match"`.
- **Hash affinity.** Start a temporary gateway on an unused loopback port with `--worker "mock-a=$MOCK" --worker "mock-b=$MOCK_B" --policy prefix-hash --prefix-index-bytes 51200 --affinity-load-gap 1`. Once both workers are up, send four concurrent completions with a fresh shared prefix and `X-Mock-TTFT-Ms: 650`. All four use the same `X-Worker-ID`, and the logs show `affinity` even when the chosen worker already has multiple requests in flight. Stop the temporary gateway when finished.
- **Speculation setting.** Start a temporary gateway on an unused loopback port with the same two workers, `--policy prefix-aware --index-speculation in-flight` and no `--prefix-index-bytes`. `/debug/workers` shows `"index": {"feed": "none", "speculation": "in-flight"}`. Hold two streams on a fresh prefix with `X-Mock-TTFT-Ms: 1500`: both go to one worker (`no_match`, then `affinity`), and its `indexed_blocks` is 39 while they run. Cancel one with `curl --max-time 0.5`, and the count stays 39 until the other ends, then is 0. A later request with that prefix logs `no_match`. Repeat with `--index-speculation none`: every request logs `no_match`. `$GW_PREFIX` shows `"lru"`. Stop the temporary gateways when finished.
- **Proof.** Save the headers, timings, `/debug/workers` and metrics output, and the matching log lines under `"$RUN_DIR/prefix-routing/"`.

## Gotchas

- The mocks' caches are shared with `$GW` and `$GW_FLEET`, and each gateway only knows about its own requests. Compare predicted with counted hits before driving the other gateways, or the counters include their traffic.
- The default minimum shared beginning is 1024 bytes. A final partial 256-byte block contributes zero matched bytes.
- Chat requests are not indexed. They always log `no_match` and `"prompt_bytes": 0`.
- Equal matches go to the less busy worker, so once both workers have a prefix its requests can alternate.
- curl's `time_starttransfer` is the status line, which the mock sends before prefill. Read `total`, or `ttfb_ms` in the gateway log.
- The mock's cache is a model of vLLM's. Agreement here says the index works, not that it predicts a real engine.
