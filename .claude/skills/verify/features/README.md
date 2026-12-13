# AdaptiveServe verification map

This directory is the maintained source for verifying the gateway's user-facing behavior. Read this index before driving, then use the matching feature file as the recipe. Keep it current: a change that adds or alters user-facing behavior updates or adds a feature file in the same commit, and `/pstack:maintain-verification-skill` audits the whole map at each weekly gate.

## Baseline preconditions

- A stack launched by `verify.sh launch` in this run, with `state.env` sourced (`$GW`, `$GW_DEAD`, `$MOCK`, `$RUN_DIR`).
- `verify.sh doctor "$RUN_DIR"` printed no `FAIL`.
- Default launch settings: idle timeout 1s, request cap 4s, TTFT 50ms, ITL 10ms. Recipes that depend on these values say so.

## Driving conventions

- One `X-Request-ID: verify-<feature>-<n>` per drive, so the client output, gateway log and mockworker log line up.
- Use `curl -sSN` for streams. Use `-D -` when headers are part of the proof.
- Fault injection goes through `X-Mock-*` request headers only. Never restart the stack with different flags in the middle of a recipe.
- Read `verify.sh metrics "$RUN_DIR"` before and after any drive whose proof is on the upstream side.

## Proof and skip reporting

- Capture the client view and the gateway's `request finished` line for every drive.
- Expected truncation: no `data: [DONE]`, curl exit 18, and `"truncated": true` in the log.
- Report an unreachable path with the attempted command and the unmet precondition. Never report it as verified through another path.
- All results are mock-backed. Say so.

## Feature entry contract

Each feature file has an H1 and one paragraph on the user-visible behavior, then exactly four H2s in this order: `Sub-features`, `How to get to it (user POV)`, `Driving it with verify.sh + curl` (starting with `Preconditions:`), and `Gotchas`. Keep implementation details out. Name only user paths, headers, commands and observable proof.

## Features

- [Streaming completions](./streaming.md): text and chat streams arrive token by token and end with `[DONE]`; non-streaming requests return one JSON body.
- [Client cancellation](./client-cancel.md): a client that disconnects stops the worker's generation.
- [Timeouts](./timeouts.md): a silent worker is cut off by the idle timer, a slow-but-alive one is not, and the request cap bounds total time.
- [Upstream failures and bad requests](./upstream-failures.md): a worker crash truncates the stream, a down worker is 502, an oversized body is 413.
- [Request IDs](./request-ids.md): `X-Request-ID` is kept or replaced, echoed, forwarded and logged, along with `X-Worker-ID`.
