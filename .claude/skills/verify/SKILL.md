---
name: verify
description: Drive the AdaptiveServe gateway the way a client does (real mockworker + gateway processes, real HTTP/SSE via curl) and capture proof. Use after any change to gateway/ or mockworker/, before claiming a gateway behavior works, or when asked to verify streaming, cancellation, timeouts, error mapping or request IDs. Complements `make test`; does not replace it.
---

# Verify AdaptiveServe

The user-facing surface is the gateway's HTTP API (`/v1/completions`, `/v1/chat/completions`, `/healthz`), consumed by SSE clients. This skill launches a disposable local stack and drives it with `curl`. No GPU is needed: the mockworker stands in for vLLM, and its per-request headers inject faults.

Feature recipes live in [`features/`](features/README.md). Read the index, then the feature file for what you changed. A proof that drives one convenient path is incomplete when the map lists others.

The harness is `.claude/skills/verify/scripts/verify.sh`. Run it from the repo root. The repo path contains a space, so always quote `"$RUN_DIR"`.

## Launch

```bash
RUN_DIR=$(.claude/skills/verify/scripts/verify.sh launch)
source "$RUN_DIR/state.env"   # sets MOCK, GW, GW_DEAD, *_PID, IDLE_TIMEOUT, REQUEST_TIMEOUT, GIT_REV
```

It runs `uv sync`, picks free ports, and starts three processes from `.venv/bin/python`:

- mockworker at `$MOCK` (TTFT 50ms, ITL 10ms)
- gateway at `$GW` → mockworker, with `--idle-timeout 1s --request-timeout 4s` so timeout paths finish in seconds
- gateway at `$GW_DEAD` → a port nothing listens on (proves the upstream-down path)

It is ready when the command prints `RUN_DIR`: it has already waited for `/health` and both `/healthz`. Tunables: `VERIFY_IDLE_TIMEOUT`, `VERIFY_REQUEST_TIMEOUT`, `VERIFY_TTFT`, `VERIFY_ITL`; `PYTHON=/path/to/python` skips `uv sync`. Each launch uses fresh ports and its own run dir, so parallel runs never share an instance. Never drive the user's own `make run-gateway` instance on :8080.

## Doctor

```bash
.claude/skills/verify/scripts/verify.sh doctor "$RUN_DIR"
```

Read-only. Checks that each recorded PID is alive, that each port is owned by that PID (`lsof`), and that the health endpoints answer. It prints the git rev and timeout settings. Run it before the first drive and after any surprising result. On `FAIL`, run cleanup and relaunch; don't drive a doubtful instance.

## Drive

Plain `curl` against `$GW`. Always pass `-N` for streams and an `X-Request-ID: verify-<feature>-<n>` header so the drive can be found in both logs. Fault injection goes on the request and the gateway forwards it to the mockworker:

| Header | Effect |
|---|---|
| `X-Mock-TTFT-Ms: N` | delay before the first token (silence after the status line) |
| `X-Mock-ITL-Ms: N` | delay between tokens |
| `X-Mock-Fail-After: N` | worker drops the connection after N tokens (simulated crash) |

Upstream-side truth comes from `.claude/skills/verify/scripts/verify.sh metrics "$RUN_DIR"`, which prints the mockworker's `mock_requests_total{outcome=started|completed|cancelled|failed}` counters. Read them before and after a drive.

Gateway truth is the `request finished` JSON line in `"$RUN_DIR/gateway.log"`: `request_id`, `status`, `outcome`, `truncated`, `bytes`, `duration_ms`, `ttfb_ms`, `worker`. Outcomes: `ok`, `bad_request`, `no_worker`, `client_cancelled`, `upstream_error`, `upstream_idle_timeout`, `request_timeout`, `client_write_error`.

## Evidence

Write each drive's proof under `"$RUN_DIR/<feature-id>/"`: the curl command, its output (`-D -` for headers when they matter), curl's exit code, the elapsed time for timeout paths, the matching `request finished` log line(s), and the metrics before/after when the upstream side matters.

Proof standards:

- Drive the real path: client → gateway → mockworker over sockets. No in-process calls or test fixtures.
- Prove both sides. The client view (status, stream ends with `data: [DONE]` or is cut) and the gateway log line must agree, and for cancellation the mockworker must show the cancel too.
- A truncated stream is a pass only when the feature expects truncation. curl exit `18` ("transfer closed with outstanding read data") is how truncation looks from the client.
- Label results as mock-backed. Nothing here says anything about real vLLM or GPU behavior.

`runs/` is gitignored, so evidence never gets committed. The prompts used here are dummy strings; never put real prompts in a drive.

## Cleanup

```bash
.claude/skills/verify/scripts/verify.sh cleanup "$RUN_DIR"
```

Kills only the three PIDs recorded in `state.env` (SIGTERM, then SIGKILL after 5 s), never by process name. `"$RUN_DIR"` and its evidence stay. Run cleanup after failed iterations too, so ports and processes are not stranded.

## Out of reach locally

Real vLLM replicas, GPU baselines and Slurm jobs (`deploy/slurm/`) need the cluster. Report those as `verified-unreachable` with the prerequisite (cluster access, GPU node) rather than as verified by the mock.
