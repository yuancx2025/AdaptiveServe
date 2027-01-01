# Cache events

A gateway started with `--index-feed events` listens to the cache events its workers publish, as vLLM does with `--kv-events-config`. It then knows what each worker has cached instead of guessing from the prompts it sent: it notices evictions, needs no `--prefix-index-bytes`, and after a restart it catches up with a replay. `GET /debug/workers` shows for each worker what the events say. With `--index-shadow`, other index settings only watch, and the request log says what each of them would have done.

## Sub-features

- `follows-events` sends a prompt to the worker whose cache holds its beginning, even if another client put it there.
- `notices-evictions` stops following a prefix that the worker evicted.
- `burst` keeps simultaneous requests with a new prefix together, before any event can arrive.
- `restarted-gateway` knows the caches again as soon as it is ready.
- `restarted-worker` starts a new `generation` and forgets the old cache.
- `lost-events` are fetched from the replay address.
- `wrong-address` is reported, although replays keep the index right.
- `shadow-views` log `matched_bytes` and the `worker` the request would have gone to (`null` if a request limit would have rejected it), and never change the routing.

## How to get to it (user POV)

- Start each vLLM with `--kv-events-config '{"enable_kv_cache_events": true, "publisher": "zmq", "endpoint": "ipc:///PRIVATE/a.pub", "replay_endpoint": "ipc:///PRIVATE/a.rep"}'`. Events contain prompts, so use a directory that only you can read.
- Start the gateway with `--index-feed events --index-tokenizer tokenizer.json` and `--worker-events a=ipc:///PRIVATE/a.pub,ipc:///PRIVATE/a.rep` for each `--worker`. To only watch, leave out `--index-feed` and add `--index-shadow events/in-flight`.

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index. `$GW_EVENTS` follows the events of `mock-a` and `mock-b`, with a load gap of 3 and the shadow views `none/lru` and `events/none`.
- `body() { "$PYTHON" -c 'import json,sys; print(json.dumps({"prompt": sys.argv[1]*10000 + sys.argv[2], "max_tokens": 2, "stream": True}))' "$1" "$2"; }` makes a request with a 10 KB prefix, 39 blocks. Use a letter not used before in this run.

- **Follows events.** Send `body e 1` straight to `$MOCK_B`, then `body e 2` to `$GW_EVENTS`. It goes to `mock-b` with `"route_reason": "affinity"` and `"prefix_matched_bytes": 9984`, although this gateway never sent the prefix there. In the same log line, `shadow` has `"none/lru": {"matched_bytes": 0, ...}`. `/debug/workers` shows `"feed": {"blocks": ..., "trusted": true, "complete": true, "live": true, "generation": 0, ...}`.
- **Notices evictions.** Send `body` with six other letters straight to `$MOCK_B`: more than its 200 blocks. `body e 3` to `$GW_EVENTS` now logs `"route_reason": "no_match"`.
- **Burst.** Hold three streams on a fresh prefix with `X-Mock-TTFT-Ms: 700` (the idle timeout is 1s), sent together. All go to one worker (`no_match`, then `affinity`). In each later line, `shadow` has `"events/none": {"matched_bytes": 0, ...}`: events alone knew nothing yet.
- **Lost events.** `curl -sS "$MOCK/mock/kv-events" -d '{"lose": 2}'`, then three requests with fresh letters straight to `$MOCK`. Within a second, `feed.last_seq` for `mock-a` has grown by 3, and `feed.blocks` by 117, or to 200 if its cache filled up.
- **Restarted worker.** `verify.sh stop-mock "$RUN_DIR" b`, wait for `down`, `verify.sh start-mock "$RUN_DIR" b`, source `state.env`, wait for `up`. Within two seconds `feed` shows `"generation": 1` and `"blocks": 0`, and `gateway-events.log` has one `engine restarted` line.
- **Restarted gateway.** Start a second gateway on a free loopback port with the flags of `$GW_EVENTS`. Its first `/debug/workers` shows the same `feed.blocks` as `$GW_EVENTS`, and a repeat of a cached prefix logs `affinity` as its very first request. Stop it when finished.
- **Wrong address.** Start a second gateway like that, but with a path nobody listens on as the first address of `mock-a`. Then send five or more requests with fresh letters straight to `$MOCK`, about 1.5 s apart. `feed` for `mock-a` stays up to date, but shows `"live": false`, and the log has one line `cache events come only with replays`. `mock-b` stays `"live": true`. Stop it when finished.
- **Proof.** Save the headers, `/debug/workers` before and after, and the matching log lines under `"$RUN_DIR/cache-events/"`. `grep -c` for the repeated letters in every gateway log is 0.

## Gotchas

- An event arrives when a prompt's prefill ends, not when the request is sent. Wait a moment before reading `feed`.
- An idle worker publishes nothing. After `POST /reset_prefix_cache` the index stays full until the next request.
- A gateway can only learn about blocks whose events the worker still holds (`--kv-events-buffer`, 10,000 batches here). `"complete": false` says that some are missing.
- Shadow views share the events but keep their own guesses, so `$GW_EVENTS` shows what `$GW_PREFIX`'s index would say only for the requests that `$GW_EVENTS` got.
