# Metrics

`GET /metrics` on a gateway answers in the Prometheus text format: how every client request ended, how long its first byte took, and what each worker is doing now. The numbers agree with the request log and, on a gateway started with `--worker`, with `/debug/workers`. Each `/v1/*` request counts once, when it ends, whatever its outcome. A request that waits more than 1 s for its first byte shows as overdue while it waits. Reading `/metrics` is not a request: it reserves no worker and is not counted.

## Sub-features

- `counted-once` adds 1 to `adaptiveserve_requests_total{endpoint,outcome}` per request, and to `adaptiveserve_attempts_total{worker,outcome}` if a worker was chosen. `endpoint` is `completions`, `chat` or `other`, never the client's path.
- `streams-cut` counts responses that stopped after the status line in `adaptiveserve_streams_cut_total{outcome}`, like `"truncated": true` in the log.
- `first-byte` puts the first-byte time of requests that ended `ok` in the histogram `adaptiveserve_ttfb_seconds{worker,reason}`.
- `overdue` shows requests without a first byte after 1 s in `adaptiveserve_worker_overdue_requests{worker}`, before they end.
- `worker-state` shows `adaptiveserve_worker_up`, `_transitions_total`, `_in_flight`, `_limit` (0 without `--max-in-flight`) and `_reserved_tokens{kind}` per worker.
- `retries` counts a request that a second worker took over in `adaptiveserve_retries_total{first_worker}`, by the worker that failed.
- `settings` names the policy and the limit in the labels of `adaptiveserve_info`.
- `routing-reasons` shows, with a prefix index, `adaptiveserve_route_reasons_total{worker,reason}`, `adaptiveserve_prompt_bytes_total`, `adaptiveserve_matched_bytes_total` and `adaptiveserve_unreadable_prompts_total`.
- `static-metrics` serves the request metrics on a gateway started with `--upstream`, without the metrics about worker state.

## How to get to it (user POV)

- Point Prometheus at the gateway's API port, or run `curl` on `GET /metrics`.

## Driving it with verify.sh + curl

Preconditions:

- Baseline stack healthy per the index. No earlier drive on `$GW_FLEET` and `$GW_COST` in this run, or compare the counters before and after.
- A view without zeros and buckets: `m() { curl -sS "$1/metrics" | grep -v -e '^#' -e _bucket -e ' 0$' -e ' 0.0$'; }`.
- A request that prints its status: `send() { curl -sSN -o /dev/null -w "$1 %{http_code}\n" "$2/v1/$3" -H 'Content-Type: application/json' -H "X-Request-ID: verify-metrics-$1" "${@:4}"; }`.

- **Format, and zeros before the first request.** Run `curl -sS -D - "$GW_FLEET/metrics"`. The status is `200` and the content type `text/plain; version=0.0.4; charset=utf-8`. Every outcome is listed for each endpoint, at `0`.
- **Every request once.** Run these six, then `sleep 0.3; m "$GW_FLEET"`:
  - `send ok "$GW_FLEET" completions -d '{"prompt":"x","max_tokens":2,"stream":true}'`
  - `send chat "$GW_FLEET" chat/completions -d '{"messages":[{"role":"user","content":"x"}],"max_tokens":2}'`
  - `send crash "$GW_FLEET" completions -H 'X-Mock-Fail-After: 3' -d '{"prompt":"x","max_tokens":10,"stream":true}'` (curl exit `18`)
  - `send cancel "$GW_FLEET" completions -m 0.5 -d '{"prompt":"x","max_tokens":1000,"stream":true}'` (curl exit `28`)
  - `send bad "$GW_FLEET" completions -d '{not json'` (`400`)
  - `send path "$GW_FLEET" made-up -d '{}'` (`404`)

  `adaptiveserve_requests_total` is `1` for each of: `completions` with `ok`, `upstream_error`, `client_cancelled` and `upstream_4xx`, `chat` with `ok`, and `other` with `upstream_4xx`. `made-up` appears nowhere. `adaptiveserve_streams_cut_total` is `1` for `upstream_error` and `client_cancelled`. `adaptiveserve_ttfb_seconds_count` adds up to `2`, and its sum equals the two `ttfb_ms` values in the log. `adaptiveserve_attempts_total` equals `outcomes` in `curl -sS "$GW_FLEET/debug/workers"` and the `worker` and `outcome` pairs in `"$RUN_DIR/gateway-fleet.log"`.
- **Requests in flight.** Run `for i in 1 2 3 4; do send "held-$i" "$GW_FLEET" completions -H 'X-Mock-TTFT-Ms: 800' -d '{"prompt":"x","max_tokens":7,"stream":true}' & done; sleep 0.4; m "$GW_FLEET" | grep -E 'worker_in_flight|reserved'; wait`. Each worker shows `2` in flight and `14` reserved decode tokens. After `wait`, the same command prints nothing.
- **Routing reasons.** Run `for i in 1 2 3; do "$PYTHON" -c 'import json,sys; print(json.dumps({"prompt": "m"*12288 + sys.argv[1], "max_tokens": 4, "stream": True}))' "q$i" | send "reason-$i" "$GW_COST" completions -d @-; done`, then one chat request to `$GW_COST`. One worker has `no_match` `1` and `affinity` `2` in `adaptiveserve_route_reasons_total`, `36870` prompt bytes and `24576` matched bytes. `adaptiveserve_unreadable_prompts_total` is `1`, for the chat request. `adaptiveserve_info` names `cost-aware`.
- **A worker goes down.** Run `.claude/skills/verify/scripts/verify.sh stop-mock "$RUN_DIR" b; sleep 1; curl -sS "$GW_FLEET/metrics" | grep -E '^adaptiveserve_worker_(up|trans)'`. `mock-b` has `up` `0` and `2` transitions. After `start-mock` and 1 s, it has `up` `1` and `3` transitions.
- **Limit and retries.** `curl -sS "$GW_LIMIT/metrics" | grep -E 'worker_limit|_info'` shows `4` for both workers and `max_in_flight="4"`. The same on `$GW_FLEET` shows `0` and `"none"`. During the retry drive of [upstream failures](./upstream-failures.md), `/metrics` of its gateway shows `adaptiveserve_retries_total{first_worker="mock-b"} 1`.
- **Static gateway.** Run `send dead "$GW_DEAD" completions -d '{"prompt":"x"}'` (`502`), then `curl -sS "$GW_DEAD/metrics"`. `upstream_error` is `1`, `adaptiveserve_info` names `static`, and there is no `adaptiveserve_worker_up` or `adaptiveserve_attempts_total`.
- **Overdue.** This drive needs a stack of its own, launched with `VERIFY_IDLE_TIMEOUT=3s`. Start `send late "$GW_FLEET" completions -H 'X-Mock-TTFT-Ms: 2000' -d '{"prompt":"x","max_tokens":2,"stream":true}' &` and read `/metrics` after 0.7 s, 1.4 s and at the end. `adaptiveserve_worker_overdue_requests` for its worker goes `0`, `1`, `0`. At 1.4 s `adaptiveserve_requests_total` is still all `0`. At the end `ok` is `1`, and the `le="1.0"` bucket is still `0`: the answer was late.
- **Proof.** Save each `/metrics` output with the `/debug/workers` output and the log lines beside it under `"$RUN_DIR/metrics/"`.

## Gotchas

- The default idle timeout of 1s cuts a silent worker off exactly when its request would become overdue, so the overdue drive shows nothing on the default stack.
- A request counts when it ends. curl can return just before that, so wait a moment before reading.
- Without `"stream": true` the first byte arrives with the whole answer. Such a request reads as late, and as overdue, when the answer takes over 1 s.
- The policies that need a prefix index give a reason for every choice. The others give none, so their first-byte series say `reason="none"`. A retry has the reason `retry` under every policy. `adaptiveserve_route_reasons_total` needs a prefix index (`index` in `/debug/workers`), and then has only `spill` and `retry` under round robin and least-request. `adaptiveserve_retries_total` needs none.
- `adaptiveserve_worker_transitions_total` starts at `1`: the first probe marks the worker up.
- `adaptiveserve_ledger_corrections_total` must be `0` after every drive. Anything else is a bug in the gateway.
- `verify.sh metrics` reads the mockworkers, not the gateway.
- Counters start at `0` again when the gateway restarts.
