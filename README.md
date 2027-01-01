# AdaptiveServe

A Python (asyncio) gateway that routes LLM inference traffic across vLLM
replicas, with measured, reproducible evidence for each routing policy.

## Goal

Build and measure the layer **above** the inference engine: a streaming
gateway that picks a worker for each request using load and approximate
prefix-cache affinity, handles cancellation and failure correctly, and is
benchmarked on real GPUs with pinned configs. An honest result, negative or
neutral included, counts as success. No speedup is required.

## Week 1 milestone (Nov 30 – Dec 6, 2026)

Gate: **mock stream end to end + one real single-GPU vLLM baseline + a written
explanation of the decode bandwidth bound.**

- [x] Repo, Makefile, mock SSE worker, basic config
- [x] Minimal streaming proxy: per-chunk flush, cancellation, deadlines (first in Go, tag `go-gateway-v0.1`)
- [x] Gateway moved to Python: asyncio + uvicorn + httpx, all tests ported ([0004](docs/decisions/0004-python-gateway.md))
- [x] Slurm scripts for the baseline and for measuring gateway overhead
- [x] Run `deploy/slurm/week1-baseline.sbatch`: TTFT vs. prompt length, memory, concurrency sweep (Dec 13)
- [x] [`docs/reports/01-baseline.md`](docs/reports/01-baseline.md) with the bandwidth explanation (`learning/01_inference/kv_cache_math.py`)
- [x] [Sanitized Week 1 baseline results](experiments/raw/week1-baseline/)

## Week 2 milestone (Dec 7 – Dec 13, 2026; GPU runs Dec 14)

Gate: **two real TP=1 vLLM replicas on separate GPUs behind the gateway, routed
by round robin and least-request, with routing state checked against the
engines, failure drills on real vLLM, and a reproducible one-vs-two-replica
comparison.** No speedup is required.

- [x] Worker registry (health, in-flight requests) and round-robin / least-request policies
- [x] Reservations released exactly once on every request outcome (`Picker.release`)
- [x] Active health checks with a failure threshold; `/readyz`, `/debug/workers`
- [x] Multi-worker CLI (`--worker`, `--policy`); verify-skill features for routing and health
- [x] Slurm jobs: two TP=1 replicas on distinct GPUs, routing samples, and real failure drills
- [x] [Report 02](docs/reports/02-distributed.md): measured one-versus-two replica and routing-policy comparisons, direct-versus-gateway overhead, and failure evidence
- [x] Sanitized raw evidence for the [replica sweep](experiments/raw/week2-replicas/), [policy and failure drills](experiments/raw/week2-drills/), and [gateway overhead](experiments/raw/week2-overhead/)

## Week 3 milestone (Dec 14 – Dec 20, 2026)

Gate: **approximate prefix-aware routing on two real replicas, with the
gateway's predicted cache hits checked against what vLLM counts, and
least-request compared with prefix-aware routing on three workloads.** No
speedup is required. [Plan](docs/plans/week3-prefix-routing.md).

- [x] Worker slots freed before the client sees the end of a response ([0005](docs/decisions/0005-routing-state.md))
- [x] Mock worker with a prefix cache, so cache routing can be tested without a GPU
- [x] Prefix index and `prefix-aware` / `prefix-hash` policies ([0006](docs/decisions/0006-prefix-routing.md))
- [x] Week 3 Slurm job, shared-prefix workloads, and predicted-versus-counted cache hits in `summarize.py`
- [x] Predictions recorded before the GPU runs ([Report 03](docs/reports/03-prefix-routing.md))
- [x] Least-request vs. round robin re-run on two GPUs with that fix
- [x] Uncached prefill cost measured on one GPU
- [x] Policy comparison on two GPUs. All 54 replica comparisons were within 0.63 percentage points of vLLM’s counts ([Report 03](docs/reports/03-prefix-routing.md#gpu-3-matrix))

## Week 4 milestone (Dec 21 – Dec 27, 2026)

Gate: **a `cost-aware` policy whose reserved-work ledger returns to zero on
every request outcome, compared with round robin, least-request and
prefix-aware on two GPUs under open-loop arrivals (P2 and P3, identical
prompts and arrival times, predictions committed first), with at least one
control run on P1 or P4.** No speedup is required. Week 3's cache-estimate
(within 5 points of vLLM) and CPU (under 70% of a core) checks must still
pass. [Plan](docs/plans/week4-cost-routing.md).

- [x] PRE-1: vLLM 0.34.0 benchmark client checked on the cluster (seeded arrivals, goodput, per-row output length)
- [x] Work estimate and reserved-work ledger, back to zero on every outcome
- [x] `cost-aware` policy, `--cost-*` flags ([0007](docs/decisions/0007-cost-aware-routing.md))
- [x] Simulator with open-loop arrivals and mixed lengths; α chosen on P2/P3 and frozen; predictions committed
- [x] Week 4 Slurm job: open-loop rates, P4, goodput and offered/achieved rate in `summarize.py`
- [x] GPU pilot: rates, SLOs and α frozen
- [x] Four-policy matrix on P2/P3 plus both P1/P4 controls ([Report 04](docs/reports/04-cost-routing.md))

[GPU-4 pilot evidence](experiments/raw/week4-pilot/) · [Frozen GPU-5 design and SIMULATED predictions](docs/reports/04-preregistered-predictions.md). **Gate passed:** 52/52 cells, 83,200/83,200 completed requests with zero failures; peak gateway CPU 30% of one core and maximum per-replica cache-estimate gap 0.67 percentage points. [Validation](docs/reports/week4/validation.json). Cost-aware improves mean per-round p95 TTFT over prefix-aware by 5.3% (P2) and 4.9% (P3) at 13 req/s; the moderate-rate P2 comparison is effectively neutral and P4 is negative. See the full report for limitations and reproduction.

**Post-hoc follow-up (separate from the completed Week 4 gate):** [evidence audit, cold-start sensitivity, P4 slot-pressure diagnosis, simulated P5 mechanism screen and CPU routing verification](docs/reports/week4-followup/README.md). After two failed CPU preflights, the semantics-preserving shared index optimization passed all eight original live routing arms (worst p99 0.909 ms), 364 regression tests, ten live feature drives and exact tokenizer trace revalidation. The bounded two-GPU P5 feasibility pilot completed 2,936/2,936 requests (1,600 measured), with all four policies achieving 5.940 SLO goodput req/s and routing p99 below 1 ms on the GPU node. **Feasibility NO-GO:** cost-aware reached 4/400 strict diversions, but the gap-8 reference had 6/67 pressure ticks (8.96%, below the frozen 10% requirement). No confirmation or cost-model change is justified; the original Week 4 PASS is unchanged.

## Week 5 milestone (Dec 28, 2026 – Jan 3, 2027)

Gate: **a dead replica costs only the streams it had already started; no replica
ever holds more requests than its limit; and `cost-aware` is compared with and
without that limit on two GPUs (P2 and P4, identical prompts and arrival times,
predictions committed first).** No improvement is required.
[Plan](docs/plans/week5-admission-control.md).

- [x] A refused connection takes a worker out at once ([0005](docs/decisions/0005-routing-state.md))
- [x] One retry on the other worker, never after the status line ([0003](docs/decisions/0003-streaming-timeouts.md))
- [x] `--max-in-flight`: a request that does not fit gets a `429` and reserves nothing ([0009](docs/decisions/0009-admission-control.md))
- [x] Simulator with the limit; [predictions committed](docs/reports/05-preregistered-predictions.md) before any GPU run
- [x] Week 5 Slurm job (`deploy/slurm/week5-admission.sbatch`); rejections in `summarize.py`
- [x] Two kill drills on real vLLM: zero new 502s; the loaded survivor rejected more than predicted ([Report 05](docs/reports/05-admission-control.md#gpu-7--reliability))
- [x] Limit on and off on two GPUs: 14/14 valid matrix runs, [Report 05](docs/reports/05-admission-control.md) ([GPU-7 evidence](experiments/raw/week5-gpu7/), [GPU-8 evidence](experiments/raw/week5-gpu8/))
- [ ] Per-request evidence of the GPU runs, sanitized and committed
- [x] Rejections, the limit and retries on the dashboard ([runbook](docs/runbook.md))

**Gate passed.** Under overload (P2 at 24 req/s), 90% of the requests sent after the warm-up
were in time with a limit of 18, and none without it. At normal load both were the same. Killing
a replica caused no `502` (Week 2: 12). The survivor then rejected half of the traffic, because
half of the prefix cache was lost with the other one.

## Week 6 milestone (Jan 4 – Jan 10, 2027; started Dec 23, before Week 5)

Gate: **one command starts the whole stack with its dashboard, on mock workers;
`/metrics` agrees exactly with the request log; scraping disturbs nothing; and
faults can be named from the dashboard alone.** No GPU needed.
[Plan](docs/plans/week6-observability.md) · [Runbook](docs/runbook.md).

![Week 4's GPU run on the dashboard: four policies serve the same 13 requests per second, but only two answer in time](docs/images/dashboard-week4-replay.jpg)

*Week 4's GPU run replayed: round robin, least-request, prefix-aware, cost-aware.*

- [x] `/metrics` on the gateway, read from the state behind `/debug/workers` ([0010](docs/decisions/0010-metrics.md))
- [x] Mock worker with vLLM's slots, queue, prefill and inter-token metrics
- [x] Compose stack: two mocks, gateway, load, Prometheus, Grafana (`make observe`)
- [x] Dashboard of 13 panels, tested against a real vLLM 0.34.0 scrape and with known answers
- [x] Seven fault drills, each checked automatically (`deploy/compose/drill.py check`)
- [x] Week 4's GPU run replayed on the dashboard (`make observe-replay`)
- [ ] Five blind draws named from the dashboard alone (`drill.py blind`)
- [ ] Prometheus inside a real Slurm job (written and tested in a container, not on the cluster)
- [x] After Week 5: rejections, the limit, `spill` and retries on the dashboard

## Architecture boundary

```
 client / load generator
          │  OpenAI-compatible HTTP + SSE
          ▼
 ┌─────────────────────────────┐   THIS REPO
 │ gateway (Python, asyncio)   │   routing policy, worker registry, admission,
 │  proxy → picker → registry  │   timeouts, cancellation, one retry before the
 └─────────────────────────────┘   status line, metrics, request IDs
          │  plain HTTP to /v1/completions, /v1/chat/completions
          ▼
 ┌─────────────────────────────┐   STOCK vLLM (unmodified)
 │ vLLM worker × N (1 GPU each)│   tokenization, scheduling, batching,
 │  or mockworker on CPU       │   PagedAttention, KV cache, prefix cache
 └─────────────────────────────┘
```

The gateway never tokenizes, never touches tensors and never reproduces vLLM's
internal cache hashes. It only sees requests, response bytes, timings and
`/metrics`. Cache affinity is therefore *approximate* and labeled that way. With
`--index-feed events` it also reads the cache events vLLM can publish
([0008](docs/decisions/0008-engine-cache-events.md)). That is off by default, and
still approximate: vLLM compares tokens, and the gateway compares text.

## Environment status

| Item | Status (as of Dec 14, 2026) |
|---|---|
| GPU allocation, single GPU | ✅ RTX PRO 6000 Blackwell Max-Q, ~95 GiB visible, CC 12.0, driver 595.84 (CUDA 13.2) |
| Two GPUs, same node | ✅ Dec 1: PCIe (PHB) with peer access; NCCL all_reduce passes with socket transport. Week 2 verified separate placement on a fresh two-GPU allocation |
| vLLM environment | ✅ Python 3.12.16, vLLM 0.34.0, PyTorch 2.14.0+cu130 |
| HTTP streaming, Qwen3-8B | ✅ 3 sequential streams; not yet a controlled baseline |
| KV handoff between two workers (NIXL) | ✅ one transfer on an A6000 pair (functional check only) |
| Known workarounds | Triton attention + native sampler (FlashInfer JIT fails); NCCL socket transport |
| Controlled single-GPU baseline | ✅ Dec 13: [Report 01](docs/reports/01-baseline.md) (one run per point, prefix cache on) |
| Gateway on cluster | ✅ Dec 14: three validated direct-versus-gateway pairs |
| Two replicas on cluster | ✅ Dec 14: real RR and least-request routing, cancellation, kill/restart, and benchmark matrix |
| Local dev (Mac) | Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/); `uv sync` (no Go needed) |

Details and failed attempts: [`docs/notes/environment.md`](docs/notes/environment.md).

## Quick start (no GPU)

```bash
uv sync       # .venv with uvicorn, httpx, pytest, ruff
make test     # unit + end-to-end tests (asyncio debug mode: fails if the event loop blocks)
make smoke    # start both servers, stream one request gateway -> mockworker

# or by hand, in two terminals:
make run-mock
make run-gateway
curl -N localhost:8080/v1/completions -H 'Content-Type: application/json' \
  -d '{"model":"mock","prompt":"hi","max_tokens":20,"stream":true}'

# two workers, health-checked and routed by least-request (one server per terminal):
uv run python -m mockworker --listen 127.0.0.1:8000
uv run python -m mockworker --listen 127.0.0.1:8001 --itl 50ms
uv run python -m gateway --worker a=http://127.0.0.1:8000 --worker b=http://127.0.0.1:8001 --policy least-request
curl -s localhost:8080/debug/workers   # per worker: health, requests in flight and their reserved work, outcomes
curl -s -o /dev/null -w '%{http_code}\n' localhost:8080/readyz   # 200 while any worker is up, else 503
```

With Docker, `make observe` starts all of this with traffic, Prometheus and a
Grafana dashboard at <http://127.0.0.1:3000> (mock data). The
[runbook](docs/runbook.md) says how to read it, and `make observe-down` stops it.

To follow each worker's prefix cache, add `--policy prefix-aware
--prefix-index-bytes N`, where N is a replica's KV cache size in tokens, times the
bytes per token of your text (about 4 for ordinary English; measure it). Start the mocks with `--cache-blocks 3000 --prefill-per-block 5ms` to
see the effect without a GPU. `--policy cost-aware` uses the same index but
weighs what the cache saves against each worker's reserved work
([0007](docs/decisions/0007-cost-aware-routing.md)); set `--cost-bytes-per-token`
to the workload's measured value.

`--index-speculation` sets how long the gateway assumes a prompt it sent is
cached: `lru` (until it would no longer fit, the default with
`--prefix-index-bytes`), `in-flight` (until its request ends) or `none`. The
last two take no size and are for experiments
([plan](docs/plans/kv-indexer.md)).

`--index-feed events` follows what each vLLM reports about its cache instead of
guessing. It needs no size and notices evictions. It needs `--index-tokenizer`
(the model's `tokenizer.json`), `--worker-events ID=EVENTS,REPLAY` for each worker
(the two addresses in vLLM's `--kv-events-config`), and two packages:
`uv sync --no-dev --group events`. `--index-shadow events/in-flight` only logs what
it would have done. The mock publishes the same events, so this works without a GPU:

```bash
D=$(mktemp -d /tmp/kv.XXXX)   # private: events contain prompts
uv run python -m mockworker --cache-blocks 3000 --kv-events ipc://$D/a.pub --kv-events-replay ipc://$D/a.rep
uv run python -m gateway --worker a=http://127.0.0.1:8000 --policy cost-aware --index-feed events \
  --index-tokenizer mockworker/tokenizer.json --worker-events a=ipc://$D/a.pub,ipc://$D/a.rep
```

`--upstream` (one worker, no health checks) and `--worker` (repeatable, with
`--policy round-robin|least-request|prefix-aware|prefix-hash|cost-aware`, `--index-*`,
`--affinity-*`, `--cost-*` and `--health-*` flags) can't be mixed. With several workers, a
request whose worker fails before the client got a status line is tried once on another one
(`--retries 0` turns that off). `--max-in-flight N` limits the requests each worker holds: one
that does not fit gets a `429` at once ([0009](docs/decisions/0009-admission-control.md)).
`/readyz` and `/debug/workers` exist only with `--worker`.

## Running on the cluster

```bash
cp deploy/slurm/site.env.example deploy/slurm/site.env   # fill in; gitignored
deploy/slurm/submit.sh deploy/slurm/week1-baseline.sbatch
python benchmarks/sanitize.py runs/<run-dir>          # -> experiments/raw/<run-dir>
python benchmarks/summarize.py experiments/raw/<run-dir>/results --expect-output-len 128   # exits 1 on incomplete runs
```

The gateway job (`gateway-overhead.sbatch`) runs `python -m gateway` with
`GATEWAY_PYTHON` from `site.env`, an env with uvicorn + httpx (the vLLM env
usually has both). It also records the gateway's CPU %: the gateway is one
process on one event loop, so that is where its limit shows first.

## Layout

| Path | What |
|---|---|
| `gateway/` | `python -m gateway`; `proxy.py`: streaming ASGI copy loop, timeouts, hooks |
| `gateway/registry.py`, `router.py`, `health.py` | Week 2: worker health and in-flight state, RR / least-request, health probes |
| `gateway/kvindex.py`, `cacheview.py` | Week 3: which prompt prefixes each worker probably has cached; how long to assume so |
| `gateway/observed.py`, `kvevents.py` | what vLLM reports it has cached, and the listener for its events (off by default) |
| `gateway/cost.py` | Week 4: each request's estimated work, and the cost-aware score |
| `gateway/metrics.py` | Week 6: what `GET /metrics` tells Prometheus |
| `gateway/admission.py` | Week 5: which request fits, and what happens to one that does not |
| `mockworker/` | `python -m mockworker`: CPU fake vLLM (TTFT/ITL knobs, crash injection, prefix cache and its events) |
| `tests/unit`, `tests/e2e` | per-module tests; gateway + mockworker over real sockets |
| `learning/` | theory scripts and notes, one folder per topic |
| `benchmarks/` | run manifests, sanitizer, result summaries, route sampler, shared-prefix workloads, simulator |
| `deploy/slurm/` | sbatch scripts; site values in gitignored `site.env` |
| `experiments/raw/` | sanitized raw results (committed); `runs/` stays local |
| `docs/decisions/` | short decision records |
| `docs/notes/`, `docs/reports/` | learning notes; weekly findings |

## Roadmap

| Week | Version | Gate |
|---|---|---|
| 1 | v0.1 | Streaming mock + real single-GPU baseline |
| 2 | v0.2 | Two real GPU replicas behind the gateway (RR, least-request) |
| 3 | v0.3 | Approximate prefix-aware routing |
| 4 | v0.4 | Measured four-policy comparison on two GPUs |
| 5 | v0.5 | Buffer, then admission control and failure handling |
| 6 | v0.6 | Reproducible, observable deployment (Compose, Prometheus) |
| 7 | v0.7 | Agent-workload benchmark (+ optional speculation lab) |
| 8 | v1.0 | Documented portfolio release |
