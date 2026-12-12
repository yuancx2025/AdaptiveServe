# AdaptiveServe verification map

This directory is the maintained source for the Week 1 HTTP behavior of AdaptiveServe. Read this index, then use the matching feature file as the recipe.

The client is any HTTP caller of the gateway. The worker behind it, in this map, is `mockworker`. vLLM on a GPU is a later run and is not verified by these files.

## Baseline preconditions

- Start the pair with `.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify launch`.
- Run `doctor` and require exit 0. Use the `gw=` and `mock=` URLs it prints.
- Leave `ADAPTIVESERVE_VERIFY_ROOT` unset unless you need a second pair. The default root is `/tmp/adaptiveserve-verify`.
- Do not drive `make run-gateway`, port 8080, or port 8000 unless `doctor` printed those addresses for a pair this script started.
- The mock counters start at zero and then accumulate. Compare a before and after snapshot. Do not expect a counter to be 1 just because this is your first command.

## Driving conventions

- Start from a pair that `doctor` just accepted.
- Treat every command as literal. Keep flags and ids unchanged.
- Run commands through `.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify`.
- The script finds the repo root itself. A shell `cd` is optional.
- Cleanup removes processes and `$ROOT/run`. It does not remove `$ROOT/evidence`.

## Proof and skip reporting

- Capture the request and the resulting body, headers, or counters. A final status line alone is not proof.
- Record the feature directory under `$ROOT/evidence/<feature>/` and require `verdict.txt` to start with `pass`.
- Report an unreachable path with the command and the unmet precondition. Do not mark that path verified because a different command passed.
- `X-Mock-ITL-Ms` and `X-Mock-Fail-After` exist only on `mockworker`. Say so when the proof used them.

## Feature entry contract

Each feature file has an H1, one paragraph, and these H2 sections in order.

1. `Sub-features`
2. `How to get to it (user POV)`
3. `Driving it with adaptiveserve-verify`
4. `Gotchas`

## Features

- [Stream a completion](./stream-completion.md) covers incremental SSE for completions and chat, request id, worker id, and a body that is not buffered.
- [Check health](./health.md) covers gateway `/healthz`, mock `/health`, `/v1/models`, and an unknown path.
- [Read a full completion](./full-completion.md) covers one-shot completions and chat completions.
- [Cancel a stream](./cancel-stream.md) covers a client that closes after a few tokens, and the mock counting that cancel.
- [Truncate on worker crash](./crash-truncation.md) covers a stream that dies after headers, with no `data: [DONE]`.
