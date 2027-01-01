# AdaptiveServe verification map

This directory is the maintained source for verifying the gateway's user-facing behavior. Read this index before driving, then use the matching feature file as the recipe. Keep it current: a change that adds or alters user-facing behavior updates or adds a feature file in the same commit, and `/pstack:maintain-verification-skill` audits the whole map at each weekly gate.

## Baseline preconditions

- A stack launched by `verify.sh launch` in this run, with `state.env` sourced (`$GW`, `$GW_DEAD`, `$GW_FLEET`, `$GW_PREFIX`, `$GW_COST`, `$GW_LIMIT`, `$GW_EVENTS`, `$MOCK`, `$MOCK_B`, `$RUN_DIR`).
- `verify.sh doctor "$RUN_DIR"` printed no `FAIL`.
- Default launch settings: idle timeout 1s, request cap 4s, mock A TTFT 50ms and ITL 10ms, mock B TTFT 100ms and ITL 30ms; `$GW_FLEET` uses least-request and probes every 200ms with a threshold of 2; `$GW_PREFIX` is the same with prefix-aware routing and a load gap of 3; `$GW_COST` is the same with cost-aware routing and the default cost model; `$GW_LIMIT` is prefix-aware with a load gap of 1,000 and `--max-in-flight 4`; `$GW_EVENTS` is like `$GW_PREFIX` but follows the mocks' cache events; both mocks cache 200 prompt blocks of 256 bytes and add 5ms of TTFT per uncached block. Recipes that depend on these values say so.

## Driving conventions

- One `X-Request-ID: verify-<feature>-<n>` per drive, so the client output, gateway log and mockworker log line up.
- Use `curl -sSN` for streams. Use `-D -` when headers are part of the proof.
- Fault injection goes through `X-Mock-*` request headers, or `verify.sh stop-mock`/`start-mock` for a worker that is gone. Never restart the stack with different flags in the middle of a recipe.
- Read `verify.sh metrics "$RUN_DIR"` before and after any drive whose proof is on the upstream side.

## Proof and skip reporting

- Capture the client view and the gateway's `request finished` line for every drive.
- Expected truncation: no `data: [DONE]`, curl exit 18, and `"truncated": true` in the log.
- Report an unreachable path with the attempted command and the unmet precondition. Never report it as verified through another path.
- All results are mock-backed. Say so.

## Feature entry contract

Each feature file has an H1 and one paragraph on the user-visible behavior, then exactly four H2s in this order: `Sub-features`, `How to get to it (user POV)`, `Driving it with verify.sh + curl` (starting with `Preconditions:`), and `Gotchas`. Keep implementation details out. Name only user paths, headers, commands and observable proof.

## Features

- [Worker configuration](./worker-configuration.md): the CLI validates worker IDs and HTTP(S) base URLs before listening.
- [Streaming completions](./streaming.md): text and chat streams arrive token by token and end with `[DONE]`; non-streaming requests return one JSON body.
- [Client cancellation](./client-cancel.md): a client that disconnects stops the worker's generation.
- [Timeouts](./timeouts.md): a silent worker is cut off by the idle timer, a slow-but-alive one is not, and the request cap bounds total time.
- [Upstream failures and bad requests](./upstream-failures.md): a worker crash truncates the stream, a request whose worker is down is answered by another one or is 502, an oversized body is 413.
- [Request IDs](./request-ids.md): `X-Request-ID` is kept or replaced, echoed, forwarded and logged, along with `X-Worker-ID`.
- [Routing across workers](./routing.md): `X-Worker-ID` names the routed worker, least-request balances load, and `/debug/workers` shows in-flight requests and their reserved work returning to 0.
- [Prefix routing](./prefix-routing.md): prefix-aware can send a hot prefix to a less busy worker, while prefix-hash pins eligible prefixes to one healthy worker.
- [Cache events](./cache-events.md): a gateway can follow what the workers report about their caches, so it notices evictions, survives a restart, and logs what other index settings would have done.
- [Cost-aware routing](./cost-routing.md): requests go to the worker with the least estimated work, weighing a cached prefix against queued work, and reserved work returns to 0.
- [Request limit](./admission.md): no worker holds more requests than `--max-in-flight`; a request that does not fit goes to a quiet worker or gets a `429` at once.
- [Worker health and readiness](./health.md): a worker that fails its health checks gets no new requests until it recovers; `/readyz` is 503 when no worker is up.
- [Metrics](./metrics.md): `/metrics` counts every request once by outcome, agrees with the request log and `/debug/workers`, and shows overdue requests while they wait.
