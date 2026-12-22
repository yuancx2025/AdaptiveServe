# KV indexer plan: from guessed to observed cache state

Written December 22, 2026. Draft: only SW-0 is built. Revised the same day,
because Duke's GPUs are out of reach: only one step now needs a GPU.

**Question.** The gateway guesses what each replica has cached from the prompts
it sent there. vLLM can publish what it really stores and evicts. How much
better is routing when the gateway listens?

**Short answer from the checks below.** The index becomes more accurate and
needs no tuning, but routing on our current workloads will probably not get
faster. The plan is built to show both honestly.

**Proposed gate.** No speedup is required.

1. For every request in a trace recorded on real vLLM, the error of V0, V1, V2
   and V3 is known in tokens, against what vLLM says it reused for that request.
2. V3 routes on two real replicas and is no worse than V0 on P2 and on bursts
   (limits in GPU-6).
3. After a lost event, an engine restart or a gateway restart, the index never
   claims a block the engine does not have, apart from events still in flight.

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
| Recovery needs healthy, degraded and recovering states | vLLM has an optional replay socket (last 10,000 batches by default) but no snapshot. After clearing a worker, everything learned later is still true, only incomplete | One flag per worker, `complete`. An unrecoverable gap clears that worker |
| Four index classes and a package restructure | The versions differ in two settings: what the engine reports, and how long a guess lasts | One view with two switches, and three new files |
| Better index data improves TTFT | Week 4's cost-aware policy left the cached replica 0 times on P2 and 0.3 times per run on P3. In simulation, even a perfect index without speculation had a worse p95 than V0 on P2, in 10 of 10 seeds | Accuracy is the main result. Serving metrics check that nothing got worse |

### Matching without a tokenizer (measured on a laptop)

200 prompt pairs per text type, sharing 4,000 to 20,000 characters, Llama-3
tokenizer, Apple M5. "Truth" is the number of leading 64-token blocks the two
prompts share. **The cluster serves Qwen3, so IX-1 repeats this with its
tokenizer.**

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
| B8 at 10 req/s: bursts of 8 on a new prefix | 82.4% / 1,171 ms | 82.4% / 1,171 ms | 70.6% / 1,987 ms | 82.4% / 1,171 ms |
| P2 at 10 req/s, gateway restarted halfway | 79.9% / 1,255 ms | not run | 84.0% / 1,538 ms | 84.7% / 1,239 ms |

- V2's p95 was worse than V0's in 10 of 10 seeds, on both P2 and B8.
- V3 gave the same results as V0 wherever V0 was sized correctly and not
  restarted. That includes P3, run with 5 seeds.
- When the index cannot read some of the traffic (chat), V0's guesses go stale.
  With 30% unreadable at 10 req/s its mean error was 92 tokens and V3's was 7.
  With 50% at 8 req/s it was 483 and 39. Hits changed by 0.1 points or less and
  p95 TTFT by 4% or less, in both directions. The error is measured against what
  the simulated engine reused.
- The README tells users to size the index at four times the cache in tokens.
  On our 7.25-byte text that is 0.55 of the right size, and it costs 8 points
  of hits on P2. **This is V0's most expensive weakness, and V2 and V3 have no
  size to set.**

The simulator gives the engine and the index the same byte blocks and does not
cache generated tokens, so it cannot show tokenization error. The scripts are
throwaway. IX-3 rebuilds these cases in `benchmarks/cache_sim.py` and must
reproduce the table.

## Design

### Two switches

```text
router ── match / record / release ──> CacheView
                                        ├─ feed:        what the engine told us
                                        └─ speculation: what we assume about prompts we sent

match = told + max(0, assumed − told)      in bytes, from the start of the prompt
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
| `none` | `none` | control: no index | 57.0% / 7,562 ms | 70.6% / 1,987 ms | 56.7% / 2,815 ms |
| `none` | `in-flight` | | 65.8% / 3,497 ms | 82.4% / 1,171 ms | 62.1% / 1,604 ms |
| `none` | `lru` | **V0** | 84.5% / 2,906 ms | 82.4% / 1,171 ms | 79.9% / 1,255 ms |
| `events` | `none` | **V2** | 83.1% / 3,743 ms | 70.6% / 1,987 ms | 84.0% / 1,538 ms |
| `events` | `in-flight` | **V3** | 84.5% / 2,906 ms | 82.4% / 1,171 ms | 84.7% / 1,239 ms |
| `events` | `lru` | rejected | 84.5% / 2,906 ms | 82.4% / 1,171 ms | 84.7% / 1,239 ms |

- **Speculation handles bursts, the feed handles memory.** Each switch fixes a
  different column, and only having both on does well in all three.
- **`events` with `lru` is refused at startup.** A guess that outlives its
  request hides the evictions the engine reports. With unreadable traffic this
  pair had the same error as V0 (92 and 483 tokens), so it would look like an
  event-driven index and behave like today's.
- **V0 is one setting, not a special case.** In a prototype, `none` with `lru`
  gave the same value as today's `PrefixIndex` for every metric in 30 of 30
  runs.

Two settings stay out of the gateway and run only in the simulator and the
offline replay. A **timer** matched `in-flight` at 5 seconds and was less accurate
at 60, and it adds a number to tune. A **partial credit** of 0.5 for guesses lost
5 points of hits on B8. Each is a few lines to add if a real trace disagrees.

**Switches are set at startup, not while running.** A view that has just been
switched starts with empty guesses, and a run with two settings in it cannot be
compared with anything. To compare settings on the same live traffic, one view
routes and the others only log:
`--index-shadow events/in-flight --index-shadow events/none`. They share one copy
of what the engine reported, and each keeps its own guesses.

### Swapping how events arrive

The feed has three parts, so a new way to communicate replaces only the first.

| Part | Job | Versions |
| --- | --- | --- |
| Source | Yields raw frames with a sequence number, and replays from a number | vLLM's ZMQ socket, a recorded file |
| Decoder | Turns a frame into store, remove and clear. Detects gaps and asks for a replay | one |
| `ObservedIndex` | Applies them, and answers how much of a prompt each worker has | one |

The recorded file holds the same bytes the socket carried, so the offline replay
runs the code the gateway runs. Another engine, or a shared index service, would
need a source and maybe a decoder. Don't build those now.

### The observed index

```python
# gateway/observed.py: pure, no sockets, event loop only, nothing awaits
children: dict[Key, Counter[int]]           # parent key -> byte lengths of stored blocks
held: dict[WorkerId, Counter[Key]]          # blocks the engine says it has, with copies
engine_key: dict[WorkerId, dict[bytes, Key]]  # engine hash -> our key, for BlockRemoved
complete: dict[WorkerId, bool]              # False after a gap that replay could not fill
```

**Store.** Turn the block's token IDs into bytes with a table read once from
`tokenizer.json`. The block's key is a hash of its parent's key and those bytes.
**Match.** Start at the root. For each stored length, hash that many bytes of
the prompt and look the key up. One walk serves all workers.

Rules that come from reading vLLM 0.34.0:

- **Count copies.** vLLM can cache the same block twice, and publishes a store
  and a remove for each copy. With a plain set, the first remove would drop a
  block that is still cached.
- **Skip what cannot be keyed.** Drop blocks with an unknown parent, or with
  `extra_keys` (LoRA, `cache_salt`, images). A missed match costs one prefill.
  A false one sends requests to the wrong replica.
- **Check for a restart when a worker comes back up.** Ask it to replay the last
  batch we saw. If it no longer has that batch, or sends a lower sequence
  number, the engine restarted, so clear that worker. V0 clears on every health
  change, even when the cache survived.
- **A cache reset is published late.** `AllBlocksCleared` waits for the next
  engine step, so an idle engine says nothing. The job must send a warm-up
  request to each replica after a reset, and check the index is near empty.
- **Events contain prompts.** Token IDs are the text. The default endpoint,
  `tcp://*:5557`, listens on every interface of a shared node. Use `ipc://`
  sockets in the job's private directory, and never log a payload.

## Order

| ID | What | Needs | Files | Where |
| --- | --- | --- | --- | --- |
| SW-0 | Put today's index behind the switches, same behavior | – | `gateway/cacheview.py`, `kvindex.py`, `router.py`, `proxy.py`, `__main__.py` | laptop |
| CPU-0 | Try real vLLM on this laptop | – | none | laptop |
| IX-0 | Client that records truth per request | – | `benchmarks/`, `deploy/` | laptop |
| CPU-1 | Record traces and events on real vLLM | CPU-0, IX-0 | none | laptop |
| IX-1 | Pure index, and offline replay of V0 to V3 | CPU-1 to finish, nothing to start | `gateway/observed.py`, `benchmarks/index_replay.py` | laptop |
| IX-2 | Subscriber, mock events, shadow views | SW-0, IX-1 | `gateway/kvevents.py`, `app.py`, `__main__.py`, `mockworker/`, ADR 0008 | laptop |
| IX-3 | Route on V2 or V3 | IX-2 | `__main__.py`, `cache_sim.py` | laptop |
| GPU-6 | One measured session | IX-3, committed predictions, two GPUs | none | about 1 h 50 min |
| IX-4 | Report 05, decide the default | GPU-6 | `docs/`, `README.md`, `CLAUDE.md` | laptop |

The GPU time uses Week 4's 24 cells in 77 minutes, adjusted for each arrival rate.
SW-0, IX-1's index and IX-2's mock events need no vLLM, so they can start today,
next to CPU-0 and IX-0.

**If the GPU is still away when IX-3 is done**, publish the accuracy and
recovery results, leave V0 as the default, and start Week 5. Admission control
and failure handling can be built against the mock and CPU vLLM too. GPU-6 waits
without blocking anything.

## What the missing GPU changes

vLLM's cache bookkeeping is ordinary Python. The block pool, the scheduler, the
block hashes, the event publisher and `cached_tokens` are the same code on CPU
and GPU. Only the model's arithmetic moves. vLLM 0.34.0, the cluster's version,
publishes a CPU wheel for Apple Silicon.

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
      `"index": {"speculation": "lru"}`. IX-2 adds the feed there.
- [x] **Cost, on a laptop with 32 KB prompts:** `pick()` takes the same time as
      before (about 90 µs). Releasing a prompt takes 14 µs with `in-flight`.

**Read closely:** `release()`. A key that is never removed looks like a cached
prefix forever.

## CPU-0: Try real vLLM on this laptop

Two engines with Qwen3's real tokenizer and a tiny random-weight model:
`--load-format dummy`, one layer and a small hidden size through
`--hf-overrides`, 64-token blocks, and a cache of 3,000 blocks. The output text
is noise. The cache behaves normally, because it only sees token IDs.

- [ ] Send one long prompt twice. The second answer reports `cached_tokens`, and
      a `BlockStored` event arrives with the prompt's token IDs.
- [ ] Two engines and the gateway fit in 16 GB of memory together.
- [ ] The cache really has 3,000 blocks of 64 tokens. Set its size with
      `--kv-cache-memory-bytes`, which the CPU worker reads. I found nothing in
      0.34.0's engine files that reads `--num-gpu-blocks-override`.

vLLM calls macOS support experimental, and its documentation still says there
are no prebuilt wheels, although the 0.34.0 release has one. If it does not
work, use the Linux CPU wheel in Docker. If that fails too, call vLLM's
scheduler directly with fake model output, as its own tests do.

## IX-0: Record the truth for each request

Weeks 3 and 4 compared totals per run, where errors can cancel out. vLLM can
report the reused tokens of each request (`--enable-prompt-tokens-details`, in
the last streaming usage chunk), but `vllm bench serve` ignores the field and has no
option to send requests at given times.

- [ ] `benchmarks/trace_client.py`: reads a JSONL of prompt, output length and
      send time. Writes TTFT, latency, `cached_tokens` and request ID.
- [ ] `benchmarks/event_recorder.py`: saves each replica's raw event stream.
- [ ] Workloads: B8, U30 (30% unique chat requests), and X (Markdown, Python,
      JSON and Chinese made from this repo's files).
- [ ] **Unit:** schedule parsing, and a missing usage chunk is an error.
- [ ] **Live:** against two mocks, summed `cached_tokens` equals the mocks' hit
      counters.
- [ ] **Perf:** against two mocks, requests leave within 5 ms of their schedule
      at 13 req/s. The comparison with `vllm bench serve` moves to GPU-6.
- [ ] The job scripts run without Slurm. `common.sh` reads one Slurm variable,
      the job ID, to choose ports. With a fallback, the same scripts work on a
      rented machine.

## CPU-1: Record traces and events

V0 routes with `cost-aware`. P2, B8, U30 and X, two rounds each, at a rate the
laptop sustains. First find a rate at which several requests overlap, since a
trace with one request at a time never tests eviction or in-flight prompts.

- [ ] Per replica, summed `cached_tokens` is within 0.1% of the change in
      `vllm:prefix_cache_hits_total`. If not, stop: the truth is wrong.
- [ ] Each trace evicts blocks, and has at least four requests in flight for
      part of the run.
- [ ] Failure drills on real vLLM: kill and restart an engine, reset its cache,
      restart the gateway, and cancel requests. Keep these event streams too.
- [ ] Traces stay in `runs/`. Commit only lengths, timings and hashed keys.

## IX-1: The pure index and the offline replay

Every version sees the same requests in the same order, sent to the same
replicas, so the comparison is paired by request. V1 uses the real tokenizer
here, in the vLLM environment.

- [ ] **Unit:** store, remove, duplicate copies, unknown parent, clear, restart,
      a gap with and without replay. The test uses a random sequence of these
      and compares with a simple model of the engine's cache.
- [ ] **Replay:** with all events applied up to the request's engine step, the
      match equals `cached_tokens` for at least 99% of requests and is never
      more than one block over. This checks the matching itself.
- [ ] **Result table:** for V0, V0 at "tokens × 4", V1, V2 and V3, on each
      workload: mean error, bias, share of over- and under-predictions, and how
      often the index names the replica with the longest real match. Add the
      5-second and 60-second timers and the half credit as extra rows.
- [ ] **Perf (`benchmarks/index_bench.py`):** match, apply and memory at 2, 8
      and 32 workers, 3,000 to 100,000 blocks each, 16 to 1,024 blocks deep.
      Report batches and blocks separately.

**Decision point.** If V0's mean error is under one block (64 tokens) on U30 and
X as well, routing does not need events. IX-2 and IX-3 are then only worth it
for the restart case, the missing size setting, and what you learn from them.

**Read closely:** store, remove and match. A bug here looks like a good cache.

## IX-2: Listen in the gateway, route as before

V0 still routes. V2 and V3 run as shadow views and log their match lengths, so a
mistake cannot affect traffic. This step adds `--index-feed` and `--index-shadow`.

- [ ] **ADR 0008** before the code. It lets the gateway read vLLM's event stream,
      which the README's architecture boundary does not list today. It adds
      `pyzmq` and `msgspec`, imported only when events are on. vLLM imports
      both, so its environment on the cluster has them.
- [ ] Subscribe first, then ask for a replay from 0, then apply in order. Start
      and stop it in the app's lifespan, next to `HealthMonitor`.
- [ ] The mock worker publishes the same wire format, with switches to drop,
      repeat and delay batches.
- [ ] **E2E:** drop, repeat, reset, engine restart and gateway restart. After
      each, the index holds nothing that the mock does not.
- [ ] **Live:** a new `verify` feature file. `/debug/workers` shows observed
      blocks, `complete`, the last sequence number and the age of the last event.
- [ ] **Perf:** routing p99 stays under 1 ms with 32 KiB prompts (0.68 ms
      today), a batch of 64 blocks applies in under 1 ms, and `make test`'s
      event-loop check passes. If routing goes over, stop hashing prompts twice.

## IX-3: Route on observed state

Nothing new to build in the router: the routing view gets `--index-feed events`.

- [ ] Startup refuses `events` with `lru`, and `events` without an endpoint for
      every worker.
- [ ] **Simulator:** add the event delay, B8, the restart and unreadable traffic.
      It reproduces the tables above, and V3 is within 0.5 points of V0's hits on P2, P3 and B8.
- [ ] **Predictions committed** before GPU-6. The event delay in them is the
      simulator's, because the CPU cannot measure it.

I left out credit that depends on queue length, because `cost-aware` already
charges for the queue and would charge twice.

## GPU-6: Measured comparison

`cost-aware`, α = 0.1, three paired rounds, the version that goes first rotates.

| Workload | Conditions | Cells | Prediction |
| --- | --- | ---: | --- |
| P2 at 13 req/s | V0, V0 at "tokens × 4", V3 | 9 | V3 equals V0. The badly sized V0 loses about 8 points of hits |
| B8 at 10 req/s | V0, V2, V3, `least-request` | 12 | V2 loses about 12 points of hits to V0. V3 equals V0 |
| P2 at 10 req/s, gateway restarted, caches kept | V0, V3, second half measured | 6 | V0 recomputes prefixes that V3 still knows about |
| P2 at 13 req/s, events off | V0 | 3 | Publishing events costs less than 2% goodput |

- **Main metrics:** cache hits, uncached prompt tokens computed, and goodput.
  They vary least between rounds.
- **Also reported:** p50 and p95 TTFT for the full run and after the first 30
  seconds, both fixed now. Week 4's p95 mostly measured the cold start.
- **"No worse" means** that, averaged over paired rounds, V3 loses less than 2%
  goodput and less than 0.5 points of hits to V0. Week 4's two cache policies
  differed by up to 1.2% goodput within a round on P2, so three rounds cannot
  settle anything finer.
- [ ] Before the matrix, one P2 run with `trace_client.py` and one with
      `vllm bench serve` agree within 2% goodput.
- [ ] Report dispatch-to-event time at p50, p95 and p99, and batches per second.
- [ ] Gateway CPU below 70% of one core, no failures, `complete` true throughout.

## IX-4: Report and default

- [ ] Report 05: one table per workload with V0 to V3 as columns. V1 has
      accuracy columns only.
- [ ] Make V3 the default if it was more accurate in IX-1 and no worse in GPU-6.
      Otherwise keep V0, say so, and fix its sizing advice in `README.md` and
      `gateway/__main__.py`.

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

CPU-1 settles whether Qwen3's tokenizer matches as well as Llama-3's did. I
expect it to normalize some Unicode text first, which would make those matches
too short.

## Decisions for you

1. **Schedule.** December 22 to January 3 is the natural slot, since Week 4
   finished early and Week 5 starts with a buffer. Losing the GPU does not move
   it. The discussion's five-week version would use all the time left before
   January 24 and push out Weeks 5 to 8.
2. **Renting.** Decide only once IX-3 is done and Duke is still out of reach.
   Before then there is nothing for a rented GPU to measure.
