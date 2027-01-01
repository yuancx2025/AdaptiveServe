# CLAUDE.md

Context for Claude Code sessions in this repo. Read README.md for the project
overview; this file holds what an agent needs to work safely and in the
project's style.

## What this is

AdaptiveServe: a Python (asyncio) streaming gateway in front of stock vLLM
replicas. An 8-week learning + portfolio project (Nov 30, 2026 to Jan 24,
2027). The owner is learning inference systems; explain the *why* behind
non-obvious changes, and prefer small, reviewable steps over large rewrites.

The gateway moved from Go to Python on Dec 6, 2026
(docs/decisions/0004-python-gateway.md). The Go version is the tag
`go-gateway-v0.1`.

Current week: **Week 5** (gate: a dead replica costs only the streams it had
already started, with one retry on the other replica and never after the status
line; no replica holds more requests than `--max-in-flight`, and what does not fit
gets a `429` at once; `cost-aware` compared with and without the limit on two GPUs,
on P2 and P4, with identical prompts and arrival times and predictions committed
first). The plan is docs/plans/week5-admission-control.md and the checklist is in
the README. Most of Week 6 (metrics and the dashboard,
docs/plans/week6-observability.md) was built first, on Dec 23. Weeks 7 and 8 are in
the README roadmap. Don't build later-week features unless asked.

## Commands

- `make test`: unit + e2e tests in asyncio debug mode (must pass before any commit)
- `make lint`: ruff check everywhere + ruff format check on `gateway/ mockworker/ tests/`
- `make smoke`: start mockworker + gateway and stream one request through them
- `make run-mock` / `make run-gateway`: run them by hand (ports 8000 / 8080)
- `make observe` / `make observe-check` / `make observe-down`: the Compose stack with
  Prometheus and Grafana (needs Docker). `make observe-test` runs the dashboard's
  queries on made-up series
- `make dashboard`: writes the Grafana JSON from deploy/compose/grafana/dashboard.py.
  Never edit the JSON
- `uv sync` creates `.venv`; `uv sync --group analysis` adds numpy/pandas/matplotlib

## Verification

- `make test` proves the code from inside; the project `verify` skill
  (`.claude/skills/verify/`) proves it from outside, by launching a disposable
  mockworker + gateway stack and driving it with curl. Use it after any change
  to `gateway/` or `mockworker/` before saying a behavior works.
- The feature map (`.claude/skills/verify/features/`) is the maintained list of
  user-facing behaviors. A change that adds or alters one updates or adds its
  feature file in the same commit. Audit the whole map with
  `/pstack:maintain-verification-skill` at each weekly gate.
- Evidence goes to `runs/verify/` (gitignored). Results are mock-backed: label
  them so, and report GPU/cluster paths as unreachable locally.

## Layout rules

- One uv project at the root, run from the repo root (`package = false`):
  `python -m gateway`, `python -m mockworker`.
- Gateway modules sit under `gateway/` (proxy, then router, registry, health,
  kvindex, admission, metrics), matching the paths in the weekly plan.
- Tests: `tests/unit/` per module, `tests/e2e/` only for multi-component tests.
  Tests use real sockets (`serve` fixture in tests/conftest.py), not ASGITransport.
  One exception: request-lifecycle tests (`tests/unit/test_proxy.py`) call the
  Proxy directly with a fake client, because only there can a test cancel the
  request task or make `send()` hang. Their upstream is still a real socket.
- Runtime deps (`[project] dependencies`) stay minimal: uvicorn + httpx. pyzmq and
  msgspec, for cache events, are in the `events` group (ADR 0008).
  `prometheus-client` is a dev dependency: tests parse `/metrics` with it, the gateway
  never imports it. Analysis
  libraries go in the `analysis` group, never in the request path. vLLM is
  installed on the cluster, not via pyproject.toml.

## Gateway invariants (don't break these)

- **No whole-response timeouts.** Never use httpx's default timeout (5 s for
  everything): always pass an explicit `httpx.Timeout`, where `read` is the
  idle timer. Never add a total-stream timeout. Bound requests with the
  request cap, the idle timer and per-write deadlines instead
  (docs/decisions/0003-streaming-timeouts.md).
- **Bytes pass through untouched.** Send every chunk to ASGI `send` as it
  arrives, relay with `aiter_raw()` (never `aiter_bytes()`), and keep
  httpx's default headers (Accept-Encoding, User-Agent) off upstream requests.
  The client uses `trust_env=False`.
- **Client cancellation must cancel the upstream request** (tested in
  tests/e2e). uvicorn's `send()` silently does nothing after a disconnect:
  keep the `receive()` watcher. Never swallow `asyncio.CancelledError`.
- **No retries after the status line.** Before it, a failed attempt gets one
  retry on another worker (`Proxy._open`, ADR 0003). After it, failures can only
  truncate the stream (return without the final body message). The status line
  goes out before the first token, so "before the first byte" is too late. Between
  picking the second worker and giving up the first there must be no `await`, or a
  cancelled request leaks a slot.
- **Never block the event loop.** Hooks, pickers and anything on the request
  path must be fast and non-blocking: no sync I/O, no `time.sleep`, no heavy
  CPU work. One blocking call stalls every stream; tests fail on any callback
  over 100 ms. A loop that can run without suspending must yield on its own:
  the relay does every `_YIELD_EVERY_CHUNKS` chunks, because a backlog from
  the worker is otherwise relayed with no `await` that suspends.
- **One process only.** Routing state lives in process memory: never run the
  gateway with uvicorn `workers > 1`.
- Never log request or response bodies (prompts may be private). Log
  request IDs, timings, sizes and outcomes.
- **Routing state** (`gateway/registry.py`, `gateway/router.py`, ADR 0005).
  `Picker.pick()` selects and reserves, with the reservation as its last step
  and no `await` anywhere in it (that is what makes it atomic). The proxy
  frees the slot through `Proxy._release()`, once per reservation, before the
  client can see the end of the response; `_finish` catches requests that were
  cut short. Outcomes are counted separately (`Picker.record`), in `_finish`, or
  when the first of two attempts ends. A refused connection takes a worker out at
  once (`Registry.record_refused`), but only a real `ConnectionRefusedError`.
  `Registry.release` never raises: an unknown worker or an underflow is logged
  and clamped. Health changes
  never reset in-flight counts. Registry state is only touched on the event
  loop, never from threads (tests read it through `/debug/workers`).

- **Work ledger** (`gateway/cost.py`, `gateway/registry.py`, ADR 0007). Every
  reservation carries an estimate of its work (`Selection.work`), added to the
  worker's reserved prefill and decode tokens in `Registry.reserve` and
  subtracted in `Registry.release`. The release reads the work from the
  request's own `Selection`, so it frees exactly what was reserved; no second
  copy is kept anywhere. Same rules as the in-flight count: event loop only,
  no `await`, release never raises, each counter clamps at zero on its own.
  Every policy keeps the ledger, not only `cost-aware`.

- **Metrics** (`gateway/metrics.py`, ADR 0010). The hooks run inside every request,
  `stream_end` in the proxy's `finally`: they only count, never await and never
  raise. Worker state is read at scrape time from `Router.snapshot()`, never kept
  twice. Labels come from fixed lists, never from the client (no paths, request
  IDs or prompt text). Every series exists at 0 from the start. A renamed metric
  empties a panel without an error: `tests/unit/test_dashboard.py` catches that.

- **Admission limit** (`gateway/admission.py`, ADR 0009), off by default. The check
  and the reservation are one step inside `Picker.pick()`, without an `await`
  between them, or two requests could take the last slot. A rejection leaves no
  trace but its count: no reservation, no index entry, no turn in the rotation.
  Policies know nothing about the limit. There is no queue in the gateway on
  purpose, and a full worker is not an unhealthy one: `/readyz` stays 200.

- **Prefix index** (`gateway/kvindex.py`, `gateway/cacheview.py`, ADR 0006).
  Same ownership as the registry: event loop only, no `await`. The Router
  reaches it only through `CacheView`. `Picker.pick()` records the prompt
  right before it reserves, and the reservation stays last. `Router.release`
  hands back the prompt from the request's own `Selection`, so in-flight keys
  are removed exactly once; that release never raises. Reading a prompt never
  raises and is bounded in size. Never log prompt text or block keys, which
  includes `Selection.prompt`.

- **Cache events** (`gateway/observed.py`, `gateway/kvevents.py`, ADR 0008), off
  by default. `ObservedIndex` is pure and touched only on the event loop. The
  listener applies a whole batch without an `await`, and gives the loop back
  after each one. When in doubt a worker has nothing: it is not trusted while
  a gap or a restart is checked. (An engine that no longer has its oldest batches
  is trusted and shows `complete: false`.) A new engine process starts a new
  generation, which voids what was assumed about the old one, and
  `Selection.generation` keeps late releases from touching it. One match does a
  bounded amount of work. Shadow views never affect a request. Only
  `kvevents.py` imports pyzmq and msgspec, and only a gateway with events
  imports it. Event payloads are prompts: never log them, not even in an error.

## Data and privacy rules

- `runs/` is raw, private and gitignored. Only `benchmarks/sanitize.py` output
  in `experiments/raw/` gets committed.
- Never commit `deploy/slurm/site.env`, tokens, usernames, hostnames, node
  names or cluster paths. Put cluster-specific values in site.env.
- Every benchmark run writes `manifest.json` (git commit, versions, GPU, model
  revision, params).
- Cache state is part of every benchmark's setup. When the cache is not what is
  being measured, vary `--seed` between runs so no run replays another's
  prompts. When it is (Week 3 on), reset both engines' caches before each run
  and give paired runs the same seed.
- Report negative and neutral results honestly; label simulated (mock) results
  as simulated.

## Style

- Python ≥ 3.11, standard library first. `asyncio` for concurrency, stdlib
  `logging` with structured fields (`extra={"fields": {...}}`), type hints.
- ruff (line length 120); pytest, parametrized where it helps.
- Keep decision records short (context, decision, consequences) in `docs/decisions/`.
- Commit messages: imperative, explain why.
