# KV indexer plan: from guessed to observed cache state

Written December 22, 2026. Everything up to the GPU session is built and measured
on real vLLM with CPU timing. **IX-1's gate passed: events are worth testing, and
V0 stays the default.** GPU-6 is still planned. Building the event feed has its
own plan, [kv-events.md](kv-events.md).

**Update, December 31.** The cluster's GPUs can be used again: Week 5 is done and
its GPU runs are in [Report 05](../reports/05-admission-control.md). So GPU-6 no
longer waits for access, only for IX-3 and its committed predictions. What this
plan says below about a missing GPU was written before that.

**Question.** The gateway guesses what each replica has cached from the prompts
it sent there. vLLM can publish what it really stores and evicts. How much
better is routing when the gateway listens?

**Working hypothesis.** Events improve the cache estimate and remove V0's
capacity setting. P2 may see little serving benefit. Bursts, cache churn and
restarts test where the extra information could change a decision.

1. IX-1 measures decision-time error against vLLM's reported reuse on the
   selected replica, with coverage and recovery reported per workload.
2. EV-4 verifies that an event gap, cache reset or worker replacement cannot
   carry stale credit into routing. EV-5 enables event routing as an experiment.
3. GPU-6 measures serving impact versus calibrated V0. A default change needs
   a concrete routing or recovery benefit and must clear the serving margins.

## The four versions

| Version | Knows about the cache from | Feed | Speculation | Where it runs |
| --- | --- | --- | --- | --- |
| V0 | Prompts it dispatched, in 256-byte blocks, with its own eviction | `none` | `lru` | Gateway, today |
| V1 | The same, in the engine's 64-token blocks | `none` | `lru` | Offline replay only |
| V2 | vLLM's store and evict events | `events` | `none` | Gateway, as an experiment setting |
| V3 | V2, plus the prompts still in flight | `events` | `in-flight` | Gateway, the candidate to ship |

The versions are settings of two switches, described under Design.

## What I checked, and what it changes

| Claim in the discussion | What I found | Effect on the plan |
| --- | --- | --- |
| V3 adds speculation, which V0 to V2 lack | V0 already speculates: `pick()` records a prompt before the engine has seen it. V2 takes that away and V3 puts it back | V2 alone should be **worse** than V0 on bursts. V3 must be compared with V0, not only with V2 |
| V1 belongs on the request path | Tokenizing took 4.5–6.7 ms at p99 (table below). Our limit for all of routing is 1 ms, and Week 4 already uses 0.68 ms at 32 KiB | V1 runs offline, on the recorded trace. That still isolates what token alignment is worth |
| V2 needs the gateway to tokenize, or to copy vLLM's hash | Neither. `BlockStored` carries the token IDs. The gateway turns them into bytes when the event arrives and matches prompts as bytes | The README rule stays true: the gateway never tokenizes and never reproduces vLLM's hashes |
| Event delay is mostly propagation | vLLM 0.34.0 publishes at the end of the engine step, in `update_from_output`. The delay is queue wait plus prefill, so it is longest under load | Measure dispatch-to-event time, not socket latency |
| Predictions need a tuned TTL | A prediction is only useful while its request is in flight, and the gateway already frees each slot exactly once (ADR 0005) | A prediction ends when its request's slot is released. In simulation a 5-second timer gave the same results, and a 60-second one was less accurate |
| Recovery needs to identify the engine behind a sequence number | vLLM keeps up to 10,000 batches by default, and a new publisher starts at sequence zero | Track feed continuity per worker generation. Clear stale observations on a gap or a change of generation |
| Four index classes and a package restructure | The versions differ in two settings: what the engine reports, and how long a guess lasts | One view with two switches, and three new files |
| Better index data improves TTFT | Week 4's cost-aware policy left the cached replica 0 times on P2 and 0.3 times per run on P3. In simulation, even a perfect index without speculation had a worse p95 than V0 on P2, in 10 of 10 seeds | Accuracy is the main result. Serving metrics check that nothing got worse |

### Matching without a tokenizer (measured on a laptop)

200 prompt pairs per text type, sharing 4,000 to 20,000 characters, Llama-3
tokenizer, Apple M5. "Truth" is the number of leading 64-token blocks the two
prompts share. Qwen3's tokenizer was checked later, on real vLLM
([results](kv-events.md#what-i-tested-first)).

| Text | V0 error, 4 bytes/token | V0 error, measured bytes/token | Event match equals truth | Tokenize p99 | Event match p99 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Markdown | 309 tokens | 141 tokens | 99% | 4.9 ms | 0.06 ms |
| Python | 214 tokens | 219 tokens | 99% | 4.5 ms | 0.05 ms |
| JSON | 918 tokens | 131 tokens | 100% | 5.5 ms | 0.07 ms |
| Chinese (templated) | 990 tokens | 33 tokens | 100% | 6.7 ms | 0.15 ms |

When the event match was wrong, it was one block too long, never short. The
last block can be split into tokens differently when the text after it differs.

### Which workloads can tell the versions apart (SIMULATED)

Week 4's simulator with the index swapped, `cost-aware`, α = 0.1, 0.07256 ms
per token, 800 requests, 10 seeds. A cell is cache hits / p95 TTFT.

| Workload | V0 | V0, sized by "tokens × 4" | V2 | V3 |
| --- | ---: | ---: | ---: | ---: |
| P2 at 13 req/s | 84.5% / 2,906 ms | 76.2% / 2,998 ms | 83.1% / 3,743 ms | 84.5% / 2,906 ms |
| B8 at 10 req/s: bursts of 8 on a new prefix | 82.4% / 1,225 ms | 82.4% / 1,225 ms | 70.7% / 1,949 ms | 82.4% / 1,225 ms |
| P2 at 10 req/s, gateway restarted halfway | 79.9% / 1,255 ms | not run | 84.0% / 1,538 ms | 84.7% / 1,239 ms |

- V2's p95 was worse than V0's in 10 of 10 seeds, on both P2 and B8.
- V3 gave the same results as V0 wherever V0 was sized correctly and not
  restarted. That includes P3, run with 5 seeds.
- When the index cannot read some of the traffic (chat), V0's guesses go stale.
  With 30% unreadable at 10 req/s its mean error was 92 tokens and V3's was 7.
  With 50% at 8 req/s it was 483 and 39. Hits changed by 0.1 points or less and
  p95 TTFT by 4% or less, in both directions. The error is measured against what
  the simulated engine reused.
- The README told users to size the index at four times the cache in tokens.
  On our 7.25-byte text that is 0.55 of the right size, and it costs 8 points
  of hits on P2. **This is V0's most expensive weakness, and V2 and V3 have no
  size to set.**

The simulator gives the engine and the index the same byte blocks and does not
cache generated tokens, so it cannot show tokenization error. The scripts are
throwaway. EV-5 rebuilds these cases in `benchmarks/cache_sim.py` and must
reproduce the table.

The B8 numbers were corrected on December 22, 2026. Where two bursts overlapped, the
first version sent some prompts at another request's time. That changed p95 TTFT by
2% to 5%, hits by at most 0.1 points, and no conclusion.

## Design

### Two switches

```text
router ── match / record / release ──> CacheView
                                        ├─ feed:        what the engine told us
                                        └─ speculation: what we assume about prompts we sent

match = max(told, assumed)      in bytes, from the start of the prompt
```

| Switch | Question it answers | Settings |
| --- | --- | --- |
| `--index-feed` | What does the engine tell us? | `none`, `events` |
| `--index-speculation` | How long do we assume a prompt we sent is cached? | `none`, `in-flight` (until its request ends), `lru` (until it would no longer fit) |

Both sides answer the same question, "how many leading bytes does this worker
have?". That is why they combine although events come in token blocks and
guesses in 256-byte blocks. The router and the policies never learn which
settings are on.

**Every combination, SIMULATED.** Same setup as the table above. A cell is
cache hits / p95 TTFT.

| Feed | Speculation | | P2 at 13 req/s | B8 at 10 req/s | P2 at 10 req/s, restarted |
| --- | --- | --- | ---: | ---: | ---: |
| `none` | `none` | control: no index | 57.0% / 7,562 ms | 70.7% / 1,949 ms | 56.7% / 2,815 ms |
| `none` | `in-flight` | | 65.8% / 3,497 ms | 82.4% / 1,225 ms | 62.1% / 1,604 ms |
| `none` | `lru` | **V0** | 84.5% / 2,906 ms | 82.4% / 1,225 ms | 79.9% / 1,255 ms |
| `events` | `none` | **V2** | 83.1% / 3,743 ms | 70.7% / 1,949 ms | 84.0% / 1,538 ms |
| `events` | `in-flight` | **V3** | 84.5% / 2,906 ms | 82.4% / 1,225 ms | 84.7% / 1,239 ms |
| `events` | `lru` | rejected | 84.5% / 2,906 ms | 82.4% / 1,225 ms | 84.7% / 1,239 ms |

- **The restart column assumes a complete replay.** vLLM keeps a limited number of
  batches. If the oldest are gone, V3 does not know the most used prefixes
  ([known limits](kv-events.md#known-limits)).
- **Speculation handles bursts, the feed handles memory.** Each switch fixes a
  different column, and only having both on does well in all three.
- **`events` with `lru` is refused at startup.** A guess that outlives its
  request hides the evictions the engine reports. With unreadable traffic this
  pair had the same error as V0 (92 and 483 tokens), so it would look like an
  event-driven index and behave like today's.
- **V0 is one setting, not a special case.** In a prototype, `none` with `lru`
  gave the same value as today's `PrefixIndex` for every metric in 30 of 30
  runs.

Two settings stay out of the gateway. Both were tried in a throwaway simulation.
A **timer** matched `in-flight` at 5 seconds and was less accurate at 60, and it
adds a number to tune. A **partial credit** of 0.5 for guesses lost 5 points of
hits on B8.

**Switches are set at startup, not while running.** A view that has just been
switched starts with empty guesses, and a run with two settings in it cannot be
compared with anything. To compare settings on the same live traffic, one view
routes and the others only log:
`--index-shadow events/in-flight --index-shadow events/none`. They share one copy
of what the engine reported, and each keeps its own guesses.

### The event index and the listener

Designed in [kv-events.md](kv-events.md): one tree per worker keyed by vLLM's own
block hashes, a listener that recovers from gaps and restarts, and engine
generations.

## Order

| ID | What | Needs | Files | Where |
| --- | --- | --- | --- | --- |
| SW-0 | Put today's index behind the switches, same behavior | – | `gateway/cacheview.py`, `kvindex.py`, `router.py`, `proxy.py`, `__main__.py` | laptop |
| CPU-0 | Try real vLLM on this laptop | – | none | laptop |
| IX-0 | Client that records truth per request | – | `benchmarks/`, `deploy/` | laptop |
| CPU-1 | Record traces and events on real vLLM | CPU-0, IX-0 | none | laptop |
| EV-1, EV-2 | Build the event index and read vLLM's format | SW-0 | see [kv-events.md](kv-events.md) | laptop |
| IX-1 | Offline replay of V0 to V3, and the decision gate | CPU-1, EV-2 | `benchmarks/index_replay.py` | laptop |
| EV-3 to EV-5 | Listen, then route on V2 or V3 | IX-1's gate | see [kv-events.md](kv-events.md) | laptop |
| IX-3 | Commit the predictions | EV-5 | `benchmarks/cache_sim.py` | laptop |
| GPU-6 | Paired GPU comparison | IX-3, committed predictions, two GPUs | none | about 2 to 2.5 h for the initial matrix |
| IX-4 | KV index report, decide the default | GPU-6 | `docs/`, `README.md`, `CLAUDE.md` | laptop |

The GPU budget uses Week 4's 24 cells in 77 minutes and allows time for
the client pilot and restart setup. IX-0 and EV-1 can start independently.

**If the GPU is still away when IX-3 is done**, publish the accuracy and
recovery results, leave V0 as the default, and start Week 5. Admission control
and failure handling can be built against the mock and CPU vLLM too. GPU-6 waits
without blocking anything.

## What the missing GPU changes

The CPU run uses vLLM's own cache bookkeeping, event publisher and
`cached_tokens` reporting. Backend-specific scheduling and execution timing
can change the order of requests and evictions. vLLM 0.34.0, the cluster's
version, publishes a CPU wheel for Apple Silicon.

| Question | Real vLLM on CPU | Simulator | GPU |
| --- | --- | --- | --- |
| Do events and matching agree with vLLM's own hit counts? | **Yes** | no | not needed |
| Does Qwen3's tokenizer match as well as Llama-3's? | **Yes** | no | not needed |
| Do lost events, restarts and resets recover? | **Yes** | partly | not needed |
| How far off are V0 to V3, per request? | Yes, at CPU timing | partly | confirms |
| Does V2 lose on bursts, and is V3 no worse than V0? | no | predicts | **needed** |
| How late are events under load, and what do they cost? | no | no | **needed** |

Never report TTFT, throughput or goodput from the CPU runs. Label their
accuracy "real vLLM cache, CPU timing", because the order in which requests
finish, and so what gets evicted, depends on speed.

### Where GPU-6 can run

Checked December 22. Prices are from the providers' pages, for two GPUs and
2.5 to 3 hours including setup.

| Option | Cost | Fit |
| --- | --- | --- |
| Duke | free | Best. Same GPUs as Reports 01 to 04. [Duke's status page](https://status.oit.duke.edu/incidents/k2krph2v02ph) says a security change on December 21 blocks inbound web traffic that is not approved, and expects trouble from off campus. Research Computing is listed as operational. Try the Duke VPN, then SSH, then the OIT Service Desk |
| [Modal](https://modal.com/pricing), RTX PRO 6000 | about $20 to $25 | Same GPU family. The $30 monthly Starter credit may cover it. Needs a payment method on file. Not confirmed: two of this GPU in one container |
| [RunPod](https://www.runpod.io/pricing), RTX PRO 6000 | about $13 to $16 | Same GPU family, billed per second. Not confirmed: two GPUs in one pod |
| Kaggle, two T4s | free | Rehearsal only. About 15 GiB per GPU cannot hold Qwen3-8B with a 192,000-token cache. Quotas are from a third-party page |

Rented cards may be a different edition from Duke's Max-Q, so compare versions
within GPU-6 and never with Report 04's absolute numbers.

---

## SW-0: The switches, with today's behavior

Built December 22, 2026. A refactor first, so later steps add settings and don't
change the router.

- [x] `CacheView` has the calls the router already makes, plus `release()`. The
      running totals move into it from `PrefixIndex`, so each view has its own.
- [x] `--index-speculation none|in-flight|lru`. `--prefix-index-bytes N` alone
      still means `lru`, so existing commands and job scripts keep working.
- [x] The prompt's keys travel in the request's `Selection`, as its work does,
      and `release()` reads them from there. They are left out of its `repr` and
      never logged.
- [x] `pick()` still reserves last, with no `await` anywhere.
- [x] **Unit:** in-flight keys return to zero on every request outcome, with the
      same cases as Week 4's work ledger. Two requests with the same prefix keep
      it until both have ended.
- [x] **No change:** old and new code made the same decisions for 143,254 random
      requests under all five policies, and `cache_sim` prints the same numbers.
      Existing tests keep their assertions, except one that listed the top-level
      keys of `/debug/workers`: it now allows `index`.
- [x] `/debug/workers` and the startup log show the setting, as
      `"index": {"speculation": "lru"}`. EV-5 adds the feed there.
- [x] **Cost, on a laptop with 32 KB prompts:** `pick()` takes the same time as
      before (about 90 µs). Releasing a prompt takes 14 µs with `in-flight`.

**Read closely:** `release()`. A key that is never removed looks like a cached
prefix forever.

## CPU-0: Try real vLLM on this laptop

Use the [vLLM 0.34.0 macOS arm64 wheel](https://github.com/vllm-project/vllm/releases/tag/v0.34.0),
Qwen3's pinned tokenizer and a small Qwen3 configuration with random weights
(`--load-format dummy`). Start with one engine and a small 64-token-block
cache. Repeat with two engines and the planned capacity. Use
`--kv-cache-memory-bytes` and verify the resulting capacity in the startup log.

- [x] With one engine, send a cold prompt and a warm repeat. Verify
      `cached_tokens` in final SSE usage and the expected block-aligned reuse,
      including vLLM's last-token recomputation rule.
- [x] Capture a `BlockStored` with the expected leading token IDs, a
      `BlockRemoved` from forced cache pressure, and replay the same batches.
      Send a probe after a cache reset to observe `AllBlocksCleared`.
- [x] Start two engines with distinct live and replay endpoints and 3,000
      blocks of 64 tokens apiece. Route through the gateway, verify both replicas
      serve requests, and check memory on the 16 GB Mac.
- [x] Record the wheel, Python version, tokenizer revision, launch arguments,
      reported block counts and smoke-check results.

**Result (December 22, 2026).** The native vLLM 0.34.0 CPU wheel served
requests on the 16 GiB arm64 Mac with Python 3.12.12 and the Qwen3-8B tokenizer
at revision `b968826d9c46dd6066d109eabc6255188de91218`. The engine used eager
FP16 and a one-layer Qwen3 with random weights, a 512-token context limit,
and no checkpoint download.

- With 16 blocks, a 319-token request reported 0 cached tokens cold, 256 on
  repeat, and 0 after forced eviction. The first store carried the expected
  Qwen3 token IDs. The subscriber saw eviction and reset, and all seven
  live batches matched replay byte for byte.
- The engine stored a full 320-token prompt and reported 256 cached tokens on
  repeat. This exercises the final-token recomputation cap at a block boundary.
- Two replicas each reported 192,000 cache tokens (3,000 × 64), using
  98,304,000 cache bytes apiece. Four gateway completions reached replicas
  A, B, A, B with 0, 0, 256 and 256 cached tokens. Both event streams matched
  their private IPC replay sockets. Combined process-tree RSS was about
  927 MiB in a post-request snapshot.

CPU-1 can use the native setup to record traces at CPU timing.

## IX-0: Record per-request reuse and decision timing

Send one prompt per request with streaming and
`stream_options.include_usage=true`. Enable `--enable-prompt-tokens-details`
in vLLM. The final usage chunk supplies the prompt length and `cached_tokens`.

- [x] `benchmarks/trace_client.py` reads prompt, output length and scheduled
      send time from JSONL. Record request ID, selected worker, scheduled and
      actual send times, TTFT, latency, outcome, prompt tokens and cached
      tokens. Join to the gateway's route-decision and upstream-release times
      by request ID. Record absent usage as missing, including on cancellation.
- [x] `benchmarks/event_recorder.py` records raw frames with worker, generation,
      sequence and local receive time. Use a common clock with the gateway.
      Keep publisher timestamps for diagnosing transport delay.
- [x] Use P2, B8 (eight arrivals sharing a fresh prefix), U30 (30% unique
      chat requests), and X (shared prefixes in Markdown, Python, JSON and
      Chinese). Record the routeability of each input.
- [x] Test schedule parsing, complete SSE usage and missing usage. Against
      two mocks, reconcile completed requests and cache-hit tokens. At
      13 req/s, check actual send jitter against the 5 ms target, including B8.
- [x] Run the job scripts without Slurm. Give `common.sh` a fallback for its
      Slurm job ID when choosing ports.

**Result (December 22, 2026).** Built, with `scripts/cpu-record.sh` to run all of
it on two CPU engines. The recorder is the gateway's own listener with a file. One
target is not met: with two engines on the same laptop, sends were late by 6 to 21
ms at p99, not 5. The recordings have the real send and routing times, so this
does not affect the scores.

## CPU-1: Record traces and events

Route with cost-aware V0. Record two rounds each of P2, B8, U30 and X at a rate
the laptop can sustain. Confirm overlapping requests and eviction where the
workload is intended to create cache pressure.

- [x] Reconcile summed `cached_tokens` with the change in
      `vllm:prefix_cache_hits_total` per replica and engine lifetime in clean,
      drained runs. Investigate a discrepancy over 0.1% before scoring the run.
      vLLM counts hits at admission, so an interrupted stream may contribute to
      the counter without a final usage chunk.
- [x] Record separate failure drills for cancellation, cache reset, engine
      restart and gateway restart. Count all outcomes and missing usage, and
      retain failure requests in the event timeline.
- [x] Keep raw traces and event payloads in `runs/`. Commit only sanitized
      evidence such as lengths, timings and opaque identifiers.

**Result (December 22, 2026).** Two rounds each of P2, B8, U30 and X, 2,000 requests
at 40 req/s, and four drills. One more engine crash, on U30, was recorded later.
Evidence is in
[experiments/raw/kv-index-cpu1](../../experiments/raw/kv-index-cpu1).

- In a separate U30 run of 600 requests, made afterwards, the summed `cached_tokens`
  equals vLLM's own counters exactly on both engines (581,888 and 525,312 tokens).
  The scored runs did not save the counters. `cpu-record.sh` does so now.
- No event was missing in any recording, as far as that can be checked. One had an
  engine killed and restarted after 15 of 80 seconds. What an engine sent last
  before it died cannot be asked for again.
- After cancelled requests and after a cache reset, the index still agreed with
  vLLM on 40 of 40 requests (`benchmarks/vllm_index_check.py`).

## IX-1: Validate the index and replay routing decisions

Keep the assignments fixed across versions. The serving replica supplies
`cached_tokens` for each completed request with usage. Use the pinned Qwen3
tokenizer offline to express each prediction in tokens. Keep the eviction
policy and effective capacity comparable between V0 and V1 so that V1 tests
token boundaries. Calibrate V0 capacity on a separate sizing run, freeze it
before scoring, and keep the documented “tokens × 4” setting as a control.

- [x] **Unit checks.** In EV-1 and EV-2.
- [x] **Engine-time replay.** Validate the byte matcher against independently
      captured cache state immediately before prefix lookup. Apply vLLM's
      last-token cap and block alignment. Use an instrumented engine run or
      deterministic fixtures for this check. Wire batches are published after
      the engine step and lack a per-request lookup boundary. On eligible
      real requests with a verified lookup boundary, target at least 99% exact
      matches and investigate any overprediction larger than a block.
- [x] **Decision-time replay.** Use only events received before the gateway's
      pick and speculative requests still outstanding at that time. Compare
      V0, the documented V0 sizing, V1, V2 and V3 against the selected
      replica's actual reused tokens. Report coverage, mean absolute error,
      signed bias, p95 positive error, and the fraction overpredicted by
      more than one block. Break out bursts, churn and recovery windows.
- [x] **Routing decisions.** Replay the policy on the same pre-pick queue
      snapshot and report where the versions choose different replicas.
      Score best replica and missed reusable tokens only with independent
      cache state for every eligible replica. A fixed-route SSE trace labels
      only the replica that actually served the request.
- [x] **U30 coverage.** Score readable completions under real chat-driven
      cache churn. Report chat coverage separately and retain chat requests
      in the event timeline.
- [x] **Perf.** Use `benchmarks/index_bench.py` to measure match, apply and
      memory first at two workers with 3,000 blocks each. Keep the 8- and
      32-worker cases and larger block counts as scaling checks.

**Decision gate.** Keep calibrated V0 as the default. Defer live event routing
if V0's mean absolute error and p95 overprediction are both within one block
on eligible completions in each workload, and there is no recurring routing
disagreement or recovery deficit worth testing. Proceed to shadow mode if
V3 consistently reduces large errors on B8, U30 or X and changes decisions,
or if it demonstrably restores useful cache credit after a gateway restart.
Use the second CPU round to check that the signal repeats. Describe
disagreements without all-replica truth as hypotheses for GPU-6. A signed
average, a gain against the sizing control, or better match accuracy alone
is insufficient to promote V3.

**Result (December 22, 2026). Real vLLM cache, CPU timing.** V0's size was fixed
first, on a separate run with 160 prefixes: exactly the real cache size was best.
P2 cannot size V0, because its 80 prefixes are used so often that none is evicted.

*The matcher.* At the moment vLLM looked a prompt up, the index was exact for 14,751
of 14,800 requests (99.7%). The other 49 are all in X and one block too long, where
the same text became other tokens. X alone reached 98.6% and 99.0%, so its first
round is just under the 99% target.

*What each index knew when the gateway routed.* Mean absolute error in tokens, round
1 / round 2, all converted with the real tokenizer:

| Workload | V0 | V1 | V2 | V3 |
| --- | ---: | ---: | ---: | ---: |
| P2 | 61 / 61 | 0 / 0 | 0 / 6 | 0 / 0 |
| B8, bursts | 116 / 110 | 61 / 55 | **2,452 / 2,456** | 111 / 105 |
| U30, 30% chat | **180 / 200** | **123 / 144** | 16 / 24 | 6 / 10 |
| X, mixed text | 98 / 106 | 3 / 2 | 1 / 7 | 1 / 1 |

V1 is V0's guess in the engine's own blocks, without any events. What V0 has on top
of V1 is its 256-byte blocks. Where V1 does as well as V3, events add nothing.

*What the running gateway had.* It has no tokenizer and divides by its
`--cost-bytes-per-token`. That was 7.25 in every run, which fits P2's text. The
table then rounds down to whole blocks, as vLLM does and the gateway does not. That
adds 4 to 9 tokens to every version on P2:

| Workload | V0 | V2 | V3 | V3 would pick another worker |
| --- | ---: | ---: | ---: | ---: |
| P2 | 16 / 22 | 16 / 28 | 16 / 22 | 0 / 0 |
| B8, bursts | 83 / 78 | **2,514 / 2,530** | 83 / 78 | 0 / 0 |
| U30, 30% chat | **134 / 163** | 28 / 44 | 17 / 30 | 1.8% / 2.0% |
| X, mixed text | 1,577 / 1,593 | 1,563 / 1,582 | **1,563 / 1,579** | 0.6% / 0.7% |
| P2, 10 s after a gateway restart | **295 / 275** | 21 / 27 | 21 / 20 | 22% / 24% |
| The same, events older than 300 batches gone | 368 | 1,763 | **1,578** | 22% |

V0 routed every request, and V2 and V3 watched. So where V3 would have sent a
request is a prediction, and what that would have changed is not known.

**What it says**

- **V2 alone is not usable.** In bursts it misses the prefix for four of five
  requests, as simulated.
- **V3 helps where a guess cannot know better:** when unreadable traffic evicts
  blocks (V0 claims a prefix that is gone for 4 to 5% of requests, V3 for under
  1%), and after a gateway restart. Both repeat in the second round and would
  change where some requests go. These two carry the gate.
- **V3 changes nothing on P2 and B8.** In the running gateway its error is the same
  as V0's. What is left on B8 is the order in which a burst reached the engine.
- **X is not about the index.** One number of bytes per token cannot fit JSON (1.4)
  and Chinese (4.9), and 7.25 fits neither. Set to X's own average of 3.4, the
  gateway would still be 540 to 560 tokens off with V0 and 510 to 540 with V3.
- **An incomplete feed is worse than no feed, and stays so.** V0 had relearned the
  prefixes after 10 seconds. V3 still missed them for half of the requests when the
  run ended, because vLLM does not announce a block again. See
  [known limits](kv-events.md#known-limits).
- **After an engine crash it depends on the traffic.** On P2 the error over the run
  was 29 tokens for V0 and 36 for V3: on the engine that was left with all the
  traffic, V3 could not see what queued prompts were about to evict. With U30's chat
  it was 462 and 60. That run was made later, at another rate, so the traffic is not
  the only difference. Each is a single run.
- **The documented size for V0 was wrong for this text.** "Tokens × 4" has an error
  of about 700 tokens on P2 and would send 10% of requests elsewhere. The README
  now says to measure the bytes per token.

*Cost, on an idle laptop.* Two workers with 3,000 blocks each, p99
(`benchmarks/index_bench.py`): matching a 64-block prompt on both takes 0.10 ms, and
a 1,024-block prompt 0.71 ms. An index keeps about 960 bytes per block. With 32
workers and 1,024-block prompts it is 10.7 ms, far over our 1 ms limit.

**Gate: go on, with V0 as the default.** V0's error is over one block on B8, U30 and
X, by both measures. V3 removes the large errors on U30 in both rounds and would
change decisions, and it restores cache credit after a restart. Whether that makes
anything faster is what GPU-6 has to show. For its churn workload, U30 has the
largest repeatable disagreement.

## IX-3: Commit the predictions

IX-2 (listen in the gateway) and the building half of IX-3 (route on events) are
now EV-3 to EV-5 in [kv-events.md](kv-events.md).

- [ ] **Predictions committed** before GPU-6, including the churn workload
      and the serving margins. Use simulated event delay for the GPU
      predictions. Label delay measured on CPU as CPU timing.

I left out credit that depends on queue length, because `cost-aware` already
charges for the queue and would charge twice.

## GPU-6: Paired serving benchmark

Use two replicas and Week 4's cost-aware settings (α = 0.1, fixed cost
constants and SLOs). Use identical prompts, output lengths and open-loop
arrival times within each paired round. Reset or warm the replicas according
to a fixed recipe for the cell, rotate condition order, and choose the
calibrated V0 capacity before the measured runs. Keep V0's publisher on in
the primary comparisons so that V0 and V3 both pay the publishing cost.

| Workload | Conditions per round | Initial cells | Question |
| --- | --- | ---: | --- |
| P2 at 13 req/s | Calibrated V0, V3, V0 at “tokens × 4” | 9 | Does V3 preserve serving performance? How much does a V0 size of 0.55 of the right one cost? |
| B8 at 10 req/s | Calibrated V0, V2, V3 | 9 | Does in-flight speculation recover the reuse lost by events alone? |
| P2 at 10 req/s with a gateway restart | Calibrated V0, V3 | 6 | How much recompute and goodput are lost while the gateway recovers with warm worker caches? |
| One churn workload, U30 or X | Calibrated V0, V3 | 6 | Does the largest repeatable IX-1 disagreement translate into serving impact? |
| P2 at 13 req/s, publisher overhead control | Calibrated V0, publishing off, paired with the P2 calibrated V0 above | 3 | What does publishing alone cost with routing held fixed? |

Choose the churn workload and offered rate before measuring GPU results.
At the gateway restart, keep the engines and publishers running. Send the
same request schedule through the restart in both conditions and count
interrupted requests. Report a fixed recovery window measured from the
restart trigger, plus time to readiness and time to recover usable cache
credit. For the publishing control, keep routing and recorder settings
fixed and leave the publisher drain attached in the enabled case.

- **Primary measurements.** Per-round SLO goodput, cached share of prompt
  tokens, uncached prefill tokens, and failed or interrupted requests.
  Use Week 4's 1,000 ms TTFT and 40 ms TPOT thresholds. Report full-run
  p50/p95 TTFT and the fixed post-30-second window. Report recovery-window
  TTFT for the restart cell.
- **Serving margins.** Compare V3 with calibrated V0 on each workload. Allow
  up to 2% relative goodput loss and 0.5 percentage points of cache-hit loss.
  Show paired deltas, their range and uncertainty. Start with three paired
  rounds. If uncertainty crosses a margin, add paired rounds in the affected
  cells and call the result inconclusive if it still crosses. Use the round
  as the unit of replication.
- [ ] Before the matrix, pilot the trace client against `vllm bench serve`
      on the same P2 inputs and offered load. Check completions, token
      accounting, dispatch jitter and goodput within 2%.
- [ ] Report p50/p95/p99 dispatch-to-event time using a known request-to-block
      association, batches per second, gateway routing p99 and gateway CPU.
      Check no unexpected failures, no unexplained gaps, and expected
      completeness during normal operation. During the restart cell, verify
      fallback and recovery separately.

## IX-4: Report and default

- [ ] The KV index report includes coverage, decision-time error by workload, paired
      serving deltas, the publishing control, and recovery time. V1 appears
      in the accuracy tables only.
- [ ] Make V3 the default only after the recovery checks and serving margins
      pass, and the event feed shows a concrete routing or recovery benefit
      over calibrated V0. Keep V0 for an inconclusive result.

## Not in this plan

- **Chat and multi-turn matching.** Events help only if the gateway renders the
  chat template as vLLM does. This belongs with Week 7's agent workloads, and
  may matter more than anything here, since most real traffic is chat.
- Radix trees, Rust, a separate index service, or 512 workers. We run two.
- Changing α or the load gap. Policy settings stay frozen, so a difference
  comes from the index.
- A `prefix-hash` baseline with a load gap (still on your deferred list).

## What only a GPU run can settle

- Whether V2's loss on bursts is as large as simulated, and V3 closes it.
- The real event delay under load, and what publishing costs the engine.

Qwen3's tokenizer is no longer an open question. On real vLLM the byte matching
was exact for about 99% of requests in Markdown, Python, JSON and Chinese and one
block too long for the rest. It was too short for characters typed as a letter plus
an accent.

## Decisions for you

1. **Schedule.** December 22 to January 3 is the natural slot, since Week 4
   finished early and Week 5 starts with a buffer. Losing the GPU does not move
   it. The discussion's five-week version would use all the time left before
   January 24 and push out Weeks 5 to 8.
2. **Renting.** Decide only once IX-3 is done and Duke is still out of reach.
   Before then there is nothing for a rented GPU to measure.
