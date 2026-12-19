---
name: verify-adaptiveserve
description: >-
  Drive the AdaptiveServe gateway and its CPU mock worker over HTTP and prove
  streaming completions, health, full responses, client cancel, and mid-stream
  crash. Use when changing gateway/, mockworker/, or the Week 1 request path.
---

# Verify AdaptiveServe

The client talks to one HTTP gateway. This skill starts that gateway in front of `mockworker`, drives it with real HTTP, and writes proof under the evidence directory. It does not start vLLM and it does not use pytest.

Week 1 has one worker, chosen by `StaticPicker`. Routing, admission, and prefix affinity are not in this process yet. Do not treat a green run here as evidence for those later weeks.

## Launch

From the repo root, or from any working directory:

```bash
.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify launch
```

The script runs `uv sync` when `.venv` is missing, then starts:

```text
python -m mockworker --listen 127.0.0.1:<free> --model mock-model --ttft 20ms --itl 15ms
python -m gateway --listen 127.0.0.1:<free> --upstream http://127.0.0.1:<mock> --worker-id worker-0
```

Ports come from the kernel. They are not 8000 or 8080 unless the kernel hands those out. A second run needs a different `ADAPTIVESERVE_VERIFY_ROOT`. The default root is `/tmp/adaptiveserve-verify`.

Ready means all three of these are true:

- `GET /healthz` on the gateway returns 200 and an empty body.
- `GET /health` on the mock returns 200.
- `GET /v1/models` through the gateway returns 200 and the id `mock-model`.

Launch prints `launch ok` with both URLs, the worker id, the git SHA recorded at start, and the evidence directory. If that process is already healthy and the checkout is unchanged, launch prints the same line and does not start a second pair.

There is no database and no seed. A new process pair is the empty state. The mock's Prometheus counters start at zero and then count every request for the life of that process.

## Doctor

```bash
.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify doctor
```

Doctor exits 0 only when all of these hold:

- The state file names two live pids, and each command line is `python -m mockworker` or `python -m gateway` with the recorded `--listen` address.
- Each pid owns its listen socket.
- `GET /healthz` is 200 with an empty body, and `GET /v1/models` still returns `mock-model`.
- The gateway log contains this instance's address and upstream URL.
- `git rev-parse HEAD` and `git status --porcelain` match the values stored at launch.

Any other result exits 1. Do not send traffic to an instance doctor rejects. Do not attach to `make run-mock` or `make run-gateway`.

## Drive

The script is the client. It uses `httpx` with `trust_env=False` and an explicit timeout (`connect` 2s, `read` 10s, `write` 5s, `pool` 2s). There is no total timeout. Pass extra mock behavior with request headers, not with a second server:

- `X-Mock-ITL-Ms` sets the gap between tokens.
- `X-Mock-Fail-After` cuts the mock after that many tokens.
- `X-Request-ID` is echoed when it is 1 to 128 visible ASCII characters.

Subcommands, each matching one feature file:

```bash
.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify health
.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify stream
.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify stream --chat
.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify full
.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify cancel
.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify crash
```

Read `features/README.md` before choosing a command. A failure leaves `verdict.txt` with the reason and exits 1. Do not weaken a feature file to make a command pass.

These checks run against `mockworker`, not vLLM. A later run on the cluster still has to cover the steps this stand-in does not perform:

- `deploy/slurm/site.env`, the sbatch scripts, and a real GPU process.
- vLLM's own `/health`, `/v1/models`, and `/metrics` text. The mock's metric names are `mock_requests_total`.
- `X-Mock-ITL-Ms` and `X-Mock-Fail-After`. vLLM ignores them. A real crash is a dropped connection, which is the condition `crash` checks on the client side.
- TTFT and inter-token time here are `time.sleep` in the mock. They are not decode time.

`scripts/smoke.sh` remains the one-request smoke check. This skill is the one that records evidence and covers more than a happy-path stream.

## Evidence

Proof is written to `$ADAPTIVESERVE_VERIFY_ROOT/evidence/<feature>/`, default `/tmp/adaptiveserve-verify/evidence/<feature>/`. Each directory gets the request or response the client saw and a `verdict.txt` whose first line is `pass` or `fail`. A drive deletes the previous `verdict.txt` before it starts. If the drive exits before `_finish` writes a new verdict, the command writes `fail` and the error. A failed rerun does not leave the earlier `pass` in place.

A pass has to show the action and the result:

- `stream` and `stream-chat` store the request JSON, response headers, SSE payloads, the gap between the first and last token, and the gateway `request finished` line.
- `health` stores the health bodies, the models JSON, and the 404 body.
- `full` stores both JSON responses.
- `cancel` stores the mock counters before the close and after the worker counts the cancel.
- `crash` stores the cut SSE body, the client error, and the gateway line with `truncated` true.

The stream gap is one run. The mock is told to wait 50 ms between tokens (`X-Mock-ITL-Ms: 50`), so four gaps are 200 ms of sleep if the gateway forwards each chunk. The command fails when the client sees the first and fifth token less than 120 ms apart. That catches a gateway that buffers the body. It does not measure GPU decode. One run is enough for that pass/fail. Do not quote the gap as a latency result.

The gateway log for these requests must not contain `verify-prompt-9f3a`. That string is the prompt on every drive.

## Cleanup

```bash
.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify cleanup
```

Cleanup reads the pid files and the state file. It sends `SIGTERM`, then `SIGKILL`, only to a pid whose command line is still `python -m mockworker` or `python -m gateway`. It deletes `$ROOT/run` and leaves `$ROOT/evidence` in place. Running it twice is fine. It does not kill by process name, and it does not stop a gateway you started with `make run-gateway`.

## Helpers

The executable entry point is `.cursor/skills/verify-adaptiveserve/scripts/adaptiveserve-verify`. It execs `.cursor/skills/verify-adaptiveserve/scripts/drive.py` with `.venv/bin/python`. Invoke the shell script. Do not import `drive.py` from tests.
