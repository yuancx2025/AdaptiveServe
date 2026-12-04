# CLAUDE.md

Context for Claude Code sessions in this repo. Read README.md for the project
overview; this file holds what an agent needs to work safely and in the
project's style.

## What this is

AdaptiveServe: a Go streaming gateway in front of stock vLLM replicas. An
8-week learning + portfolio project (Nov 30, 2026 to Jan 24, 2027). The owner
is learning inference systems; explain the *why* behind non-obvious changes,
and prefer small, reviewable steps over large rewrites.

Current week: **Week 1** (gate: mock stream end to end + one real single-GPU
baseline + decode-bandwidth explanation). Weeks 2–8 are in the README roadmap.
Don't build later-week features unless asked.

## Commands

- `make test`: Go unit + e2e tests with `-race` (must pass before any commit)
- `make lint`: gofmt + go vet
- `make smoke`: build binaries and stream one request through gateway → mockworker
- `make py-lint`: ruff over `learning/` and `benchmarks/`
- `make build-linux`: static linux/amd64 binaries for the cluster

## Layout rules

- One Go module at the root (`module adaptiveserve`). Binaries in `cmd/`,
  gateway packages under `gateway/<name>` (proxy, router, registry, kvindex,
  admission, metrics), matching the paths in the weekly plan.
- Go tests sit next to the code; `tests/e2e` is only for multi-component tests.
- Python is for offline work only (learning, benchmarks, plots). Nothing
  Python sits in the request path. vLLM is installed on the cluster, not via
  pyproject.toml.

## Gateway invariants (don't break these)

- `http.Server.WriteTimeout` and `http.Client.Timeout` stay **0**: either one
  kills long streams. Use the request context cap, the upstream idle timer and
  per-write deadlines instead (docs/decisions/0003-streaming-timeouts.md).
- Flush after every chunk; transport has `DisableCompression: true`.
- Client cancellation must cancel the upstream request (tested in tests/e2e).
- After the status line is sent, failures can only truncate the stream. Never
  retry or restart a stream that has already sent bytes.
- Never log request or response bodies (prompts may be private). Log
  request IDs, timings, sizes and outcomes.
- Routing state (Weeks 2+): reserve in-flight slots atomically at selection,
  release on success, failure *and* cancellation; never hold a lock while streaming.

## Data and privacy rules

- `runs/` is raw, private and gitignored. Only `benchmarks/sanitize.py` output
  in `experiments/raw/` gets committed.
- Never commit `deploy/slurm/site.env`, tokens, usernames, hostnames, node
  names or cluster paths. Put cluster-specific values in site.env.
- Every benchmark run writes `manifest.json` (git commit, versions, GPU, model
  revision, params). Vary `--seed` between repeated runs to avoid prefix-cache hits.
- Report negative and neutral results honestly; label simulated (mock) results
  as simulated.

## Style

- Go: standard library first; `log/slog` for logs; table-driven tests where it helps.
- Keep decision records short (context, decision, consequences) in `docs/decisions/`.
- Commit messages: imperative, explain why.
