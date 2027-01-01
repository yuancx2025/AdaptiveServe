# KV events plan: let the gateway listen to vLLM's cache

Written December 22, 2026. EV-1 to EV-5 are built, off by default. On real vLLM,
the gateway's own index was exact for 99.7% of 14,800 requests at the moment vLLM
looked them up, and one block too long for the rest
([results](kv-indexer.md#ix-1-validate-the-index-and-replay-routing-decisions)).

**Goal.** Add the missing half of the KV indexer, so that V0, V2 and V3 are
three settings of one gateway.

This plan covers building it, and replaces steps IX-2 and IX-3 of
[kv-indexer.md](kv-indexer.md). That plan covers measuring it: the workloads, the
recorded traces, the decision gate, the GPU session and the report.

**Done when**, on the mock stack:

1. Changing flags alone switches between V0, V2 and V3.
2. After lost events, an engine restart, a cache reset and a gateway restart,
   the index holds exactly the blocks the mock's cache holds.
3. With events off, routing decisions are the same as today and neither new
   package is imported.
4. Routing stays under 1 ms at p99 with 32 KB prompts on an idle machine, and
   nothing holds the event loop for 100 ms.

## The three versions

| Version | Flags | What it knows |
| --- | --- | --- |
| V0 | `--index-speculation lru --prefix-index-bytes N` | Prompts it sent, until they would no longer fit |
| V2 | `--index-feed events --index-speculation none` | What vLLM says it stored and evicted |
| V3 | `--index-feed events --index-speculation in-flight` | The same, plus prompts whose requests are still running |

V0 is built. The `in-flight` half of V3 is built (SW-0). Everything below is
about `--index-feed events`.

## Decided

- **New packages:** `pyzmq` and `msgspec`, imported only when events are on. ADR
  0008 records why. They go in a dependency group of their own, so the gateway's
  normal install stays uvicorn and httpx.
- **One tree per worker,** not one shared tree. It is simpler, and matching two
  workers takes 0.16 ms.

## How it fits together

```text
vLLM ──events──> listener ──store / remove / clear──> ObservedIndex (one tree per worker)
     <──replay──                                             │ told
                                                             ▼
router ── match / record / release ──> CacheView = max(told, assumed)
                                                             ▲ assumed
                                       in-flight, lru or none (built in SW-0)
```

Everything runs on the gateway's one event loop. The listener applies a whole
batch without an `await`, so a pick never sees half of one.

`max(told, assumed)` is all the combining there is. Both are a number of leading
bytes of the prompt. SW-0's plan wrote it as `told + max(0, assumed − told)`,
which is the same number.

## Design

### The event index: `gateway/observed.py`

A tree per worker. Its nodes are vLLM's own block hashes. Each edge is labelled
with the length and hash of the bytes of the block it leads to.

```python
blocks:   dict[EngineHash, Block]     # parent hash, byte length, digest, copies
children: dict[EngineHash | None, dict[int, dict[bytes, list[EngineHash]]]]
                                      # parent -> byte length -> digest -> blocks
```

- **Store.** Turn the block's token IDs into bytes and add an edge from its
  parent. If the hash is already there, count one more copy, because vLLM can
  cache a block twice and evicts each copy separately. The exception is an event
  that starts at the first block of a prompt: any client can make vLLM announce
  reused blocks again, and those are no copies.
- **Remove.** Count one copy less. At zero, drop the block. Its children stay,
  out of reach, until their parent is stored again. A block that arrives before
  its parent waits the same way.
- **Match.** Start at the root with the prompt's bytes. For each length stored
  there, hash that many bytes and follow the edge. Stop before the last token,
  which an engine always computes, and after a fixed amount of work.

The gateway still never tokenizes and never computes a vLLM hash. The bytes of
each token come from the model's `tokenizer.json`, read once at startup (0.16 s
for Qwen3).

Left out, because a false match costs more than a missed one: blocks with
`extra_keys` (LoRA, `cache_salt`, images) or `lookahead_token_ids`, blocks with a
token that has no bytes, and blocks outside GPU memory. Requests that vLLM does
not look up by their text match nothing: with a cache salt, log-probabilities of
the prompt, or a truncated prompt.

### The listener: `gateway/kvevents.py`

One task per worker, started and stopped next to `HealthMonitor`. vLLM numbers
its batches from 0 and keeps the last ones for replay.

| Situation | Rule |
| --- | --- |
| Starting | Subscribe first, then ask for a replay. Live batches wait in the sockets, where vLLM keeps up to 100,000. A batch that arrives twice is ignored by its number |
| A number is skipped | Ask for a replay **from the last batch we have, that one included** |
| The first batch replayed is not the one we have | A different engine process: start a new **generation** and replay from 0 |
| An old number arrives with a newer timestamp, or the right number with an older one | Batches of two processes. Ask for a replay to see which one is there |
| The replay starts too late to fill the gap | Clear the tree, mark it incomplete, continue from there |
| No batch for 1 second | Ask again. This finds a lost last batch and an idle engine that restarted |
| The engine hangs up | The socket never reconnects, so it can only bring batches of one process. The next check finds what it missed, and opens a new one |
| No answer for 5 seconds | Keep the tree but report nothing cached, until it answers. Say so once in the log |
| A batch it cannot read | Clear the tree and start again, waiting twice as long after each failure |
| A new batch while the last question is still unanswered | Drop the connection and start with a new one. Whoever answers next need not be the engine that sent it |
| New batches come only with replays, 5 times in a row | One of the two addresses is probably wrong. Say so once in the log, and show `live: false` |
| A long replay | Pause after every batch, so streams keep moving |

While a gap or a restart is being checked, the worker gets no credit from the
feed. Guesses about running requests still count.

**Generations.** A worker's generation goes up when the listener finds a new
engine process. That clears its tree and its in-flight guesses, because the new
process has none of those prompts. Each request remembers the
generation it was recorded in, and its release does nothing in a later one.
Otherwise an old request that ends late would remove a new request's guess.

### What changes in SW-0's code

Matching needs the prompt's bytes, and `Prompt` carries only hashes. `read_prompt`
will also keep the first 128 KiB when a feed is on. `pick()` takes them out again
before the prompt goes into the request's `Selection`: the request body already
has them. `Selection` also carries the generation. The policies don't change.

## What building it changed

Hostile reviews and the tests changed the design in these places:

- **Announced again is not cached twice.** Any client can make vLLM announce the
  blocks its request reuses. Counting those as copies kept evicted blocks for
  good, so an event that starts at the first block of a prompt never counts one.
- **A match has a work limit.** A prompt built for it kept the event loop busy for
  14 to 28 ms at our cache size.
- **A match can be too long.** The plan first said it never is (see Known limits).
- **The right number is not enough.** A waiting batch of the old process can have
  just the number we expect, and after an unanswered question the first number we
  hear proves nothing. Both now ask for a replay.
- **One socket hears one process.** An engine that was back within a second could
  send just the number we expected. Watching for lost connections fixed that, but
  ZeroMQ blocks its only network thread when nobody reads those events, and after
  half an hour that froze the gateway. A socket that never reconnects needs no
  watching.
- **A silent feed must be loud.** Without events every request still works, so a
  wrong address looked like a gateway that found no matches. It is now in the log.
  With only the first address wrong the feed looked healthy: replays brought
  everything, half a second late on average. That is in the log now too.
- **Addresses have no host names.** ZeroMQ looks them up on the one thread that
  serves every worker, and one slow answer silenced all of them.
- **No receive limit is needed.** vLLM's side keeps what a slow listener has not
  read yet. That costs memory there, so a listener whose questions are not
  answered closes the connection instead of leaving it unread.
- **A pause is needed after every batch.** One batch can be a whole long prompt.
  With 400 blocks in each, pausing every 8 batches made requests during a replay
  wait 43 ms for the first token instead of 11 (mock workers, on a laptop).

## What I tested first

Throwaway prototypes on a laptop. None of this is a speed result.

**Against real vLLM 0.34.0**, with CPU-0's setup: one engine, a tiny model with
random weights, Qwen3's tokenizer, a 400-block cache that kept evicting, and one
request at a time. The index's answer just before each request is compared with
the `cached_tokens` vLLM reported for it.

| Traffic | Requests | Exact |
| --- | ---: | ---: |
| Markdown, Python, JSON, Chinese | 240 | 240 |
| Markdown with chat requests in between | 40 | 40 |
| Markdown, after the engine was killed and restarted | 15 | 15 |
| Accents typed as two characters | 4 | 1, and 3 too short |

A listener that joined after 256 batches held the same blocks as the first one.
The restart had been noticed by the time the engine was healthy again. After a
cache reset, the index kept its 398 blocks until the next request, because an
idle engine publishes nothing.

**Against a stand-in** written from the source of vLLM's publisher, for cases
that are hard to force on the real one, and for cost:

| Question | Result |
| --- | --- |
| Does the tree agree with a brute-force model? | 10,000 of 10,000 checks, with duplicate copies and texts that can be tokenized in two ways |
| Match a 31 KB prompt on two workers | 0.16 ms at p99 |
| One prefix with 2,900 different continuations | 0.10 ms at p99 |
| Apply a batch of 64 blocks | 0.64 ms at p99 |
| Join after 5,000 batches, or lose 5% of live batches | Same blocks as the engine |
| The very last batch lost | Same blocks after 0.5 s, the prototype's quiet time |
| Engine restarts under steady load | Noticed after 0.05 s |
| Replay of 10,000 batches | 0.46 s in total. Holds the loop for 9 ms, or 418 ms without the pauses |

**The prototypes did not test** (EV-1, EV-4 and CPU-1 did later): generations and late releases, the 5-second rule for a silent
engine, giving no credit during a check, and real vLLM with many requests at once.

Three first ideas failed, and the design above avoids them:

- Keying blocks by their bytes claimed too much in 51 of 10,000 checks. Two ways
  to tokenize the same text could join into a chain the engine does not have.
- Ignoring every old number hid an engine restart for as long as traffic kept
  coming.
- Comparing with the last *live* number missed a restart too. After a long replay
  there may not have been a live batch yet.

## Known limits

- **A late gateway restart loses the most used prefixes.** vLLM replays only the
  batches it still holds, and by default does not announce a block again when a
  request reuses it. A popular prefix is announced once, early. In the prototype,
  a replay that missed the beginning knew 0 of the 960 blocks of the 20 most used
  prefixes.
  - We set `buffer_steps` to 100,000. On real vLLM a batch had 0.9 to 4 KB,
    depending on the workload, so a full buffer takes 90 to 400 MB per replica.
    With 1.1 to 1.7 batches per request, at 13 req/s on two replicas, it lasts 2.5
    to 4 hours. The default of 10,000 lasts 15 to 24 minutes.
  - On real vLLM, a gateway that restarted with only the last 300 batches missed
    the prefix for half of all requests, and did not recover. V0 recovers in 10
    seconds.
  - `/debug/workers` shows `complete: false` when it happens. A benchmark run
    is valid only if every worker was `trusted`, `complete` and `live` throughout.
- **Chat requests still match nothing.** The gateway cannot read them, as today.
  Their blocks do appear in the index, so evictions they cause are seen.
- **A match can be too long, nearly always by one block.** The engine compares
  tokens, and the same text can become other tokens in a new prompt. A cached
  block ends with "cat", and the new prompt says "category". On real vLLM this hit
  49 of 14,800 requests, always by one block. It can be more than a
  block when a prompt repeats text the model generated in unusual tokens, which
  a model with random weights does all the time.
- **Some text matches too short.** Qwen3 rewrites characters typed as a letter
  plus an accent before it tokenizes, so the bytes no longer agree. A tokenizer
  that adds a start token, as Llama's does, is refused at startup.
- **LoRA requests match the base model's blocks,** because the gateway does not
  know which model names are adapters. We use none.
- **Very large caches cost pauses.** At 100,000 blocks per worker, Python's
  garbage collector stops the event loop for about 20 ms now and then. At our
  3,000 it is under 2 ms.
- **A cache reset on an idle engine is invisible** until its next request. The job
  sends each replica one request after a reset.
- **Events are prompt text.** Token IDs can be read back. vLLM's default address
  listens on every network interface, so we use socket files in a private
  directory. No payload is ever logged. Recorded files stay in `runs/`.

## Steps

Each is its own pull request. EV-1 needs no new package and no download.

| ID | What | Needs | Files |
| --- | --- | --- | --- |
| EV-1 | The event index | SW-0 | `gateway/observed.py`, `cacheview.py`, `kvindex.py`, `router.py`, `proxy.py` |
| EV-2 | Read vLLM's format, live or from a file | EV-1 | `gateway/kvevents.py`, `pyproject.toml`, ADR 0008 |
| **Gate** | IX-1's scores say events are worth it | EV-2, CPU-1 | in [kv-indexer.md](kv-indexer.md) |
| EV-3 | The mock publishes events | EV-2 | `mockworker/` |
| EV-4 | Listen, but only log | Gate, EV-3 | `gateway/kvevents.py`, `app.py`, `__main__.py`, `router.py` |
| EV-5 | Route on events | EV-4 | `gateway/__main__.py`, `benchmarks/cache_sim.py`, `deploy/slurm/common.sh` |

EV-1 and EV-2 are needed even if the gate says no, because IX-1 scores V2 and V3
with them. EV-3 does not depend on the gate, so it can fill the wait.

### EV-1: The event index

- [x] `ObservedIndex` with `store`, `remove`, `clear` and `match`. Pure: no
      sockets, no new package.
- [x] `CacheView` takes an optional feed and returns `max(told, assumed)`.
- [x] The token table, read from a `tokenizer.json`. A tokenizer that does not
      work on bytes is refused at startup.
- [x] `Prompt` carries its text when a feed is on, and `Selection` never does.
- [x] Generations: a new one clears the worker's tree and in-flight guesses, and a
      release from an older one changes nothing.
- [x] **Unit:** random stores and removes against a brute-force model, with
      duplicate copies, two tokenizations of one text, and a parent removed
      before its child. Removing everything leaves the index empty.
- [x] **No change:** without a feed, decisions match SW-0's on random traffic.
- [x] **Perf:** match and apply stay at the times above, on the real code.
- [x] **Real vLLM:** the comparison above, repeated with the real code. It becomes
      a script in `benchmarks/`, outside `make test`, since CI has no vLLM.

**Read closely:** all of `observed.py`. A bug here looks like a good cache.

### EV-2: Read vLLM's format

- [x] ADR 0008: why the gateway may read engine events, and the two packages.
- [x] A decoder from raw frames to store, remove and clear. Unknown fields are
      ignored, because vLLM adds some with each version.
- [x] A source that reads recorded frames from a file. The offline replay in the
      other plan uses it, so it runs the gateway's own code.
- [x] **Unit:** a gateway with events off imports neither package. With events on
      and a package missing, startup says which one and how to install it.

### EV-3: The mock publishes events

- [x] `mockworker --kv-events ADDRESS --kv-events-replay ADDRESS` sends the same
      frames as vLLM, when a prompt's prefill ends.
- [x] The mock has no tokenizer, so each token ID is one byte, with a matching
      256-entry `tokenizer.json`. The gateway needs no special case.
- [x] Switches to lose, delay and repeat batches.
- [x] **Unit:** rebuilding the cache from the events gives the mock's real cache,
      including after a cancelled request and a reset.

### EV-4: Listen, but only log

V0 routes. V2 and V3 run beside it and log what they would have matched, so a
mistake cannot affect traffic.

- [x] The listener, with every rule in the table above.
- [x] `--worker-events ID=ADDRESS,REPLAY` for each worker, and `--index-tokenizer
      PATH`. Startup refuses a worker without an address and a missing file.
- [x] `--index-shadow events/in-flight`, repeatable. All views share the trees,
      and each keeps its own guesses.
- [x] If the listener fails, it logs, reports nothing cached for that worker and
      starts again. It never leaves an old index in use.
- [x] **E2E:** one test per row of the listener table, over real sockets. Each
      ends with the index equal to the mock's cache.
- [x] **E2E, late release:** hold a request while its worker is replaced. When it
      ends, the new request's guess is still there.
- [x] **Live:** a new `verify` feature file. `/debug/workers` shows blocks,
      `complete`, the generation, the last number, and the age of the last event.
- [x] **Perf:** routing p99 under 1 ms with 32 KB prompts and all three views on.
      On an idle laptop it is 0.37 ms, and 0.33 ms for V3 alone. **Next to two busy
      vLLM engines it was 1.1 to 2.3 ms** (p50 0.25 to 0.42 ms) in the 12 recorded
      runs, with 11 to 24 KB prompts, so GPU-6 has to check it again.

### EV-5: Route on events

Only after EV-4's recovery tests pass.

- [x] `--index-feed events` makes the routing view use the feed. `in-flight` is then
      the default speculation.
- [x] Startup refuses `events` with `lru`. A guess that outlives its request would
      hide the evictions vLLM reports.
- [x] **E2E:** a burst on a new prefix splits under V2 and stays together under
      V3. After an eviction, V0 still follows the prefix, and V2 and V3 don't.
- [x] **Simulator:** event delay, bursts, the restart and unreadable traffic move
      into `cache_sim.py` (`cache_sim indexes`). It reproduces the other plan's
      tables to within 0.5 points of hits, and V3 has the same hits as V0 on P2, P3
      and B8.
- [x] Helpers in `common.sh` for a job script that starts vLLM with events on, a
      100,000-batch buffer, and socket files in a private `/tmp` directory. Socket
      paths are limited to about 100 characters, so they cannot go in the run
      directory. The job script itself comes with GPU-6.

**The default stays V0.** Changing it is IX-4 in the other plan, after the
measurements.

## Not in this plan

- A different default, and any claim about speed. Both need the measurements.
- Matching chat requests, which means rendering the chat template as vLLM does.
- Falling back to V0's guess while a worker is incomplete. The larger buffer is
  enough for our runs, but **events should not become the default without this**:
  a gateway that restarts after a few hours would do worse than V0 for good.
- Other engines, a shared index service, or more than one gateway.
