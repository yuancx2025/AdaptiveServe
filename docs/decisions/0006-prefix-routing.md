# 0006: Approximate prefix-aware routing

Status: accepted (Dec 15, 2026). The defaults are provisional until the Week 3
GPU runs.

## Context

vLLM keeps the KV cache of finished prompts and skips prefill for any prompt
that starts the same way. With two replicas, round robin and least-request
send a repeated prefix to either one, so both compute it and both use cache
space for it. Sending it back to the same replica saves that work, but only if
the replica is not already the busy one.

The gateway cannot see a replica's cache. vLLM can publish cache events, but
using them means copying its tokenizer and block hashes, which this project
keeps out of the gateway.

## Decision

**Index.** `gateway/kvindex.py` remembers, for each worker, which prompts the
gateway sent it. A prompt is cut into 256-byte blocks, and each block's key
hashes the block together with the key before it, so counting the leading keys
a worker already has gives the shared prefix. Each worker's set is
least-recently-used, up to `--prefix-index-bytes`.

- Only a string `prompt` on `/v1/completions` is indexed. Chat messages, token
  IDs and bodies over 1 MiB match nothing. Only the first 128 KiB of a prompt
  is hashed.
- A prefix is recorded when the worker is picked, not when it answers, so
  simultaneous requests for a new prefix stay together.
- When a worker's health has changed since the last look, its entries are
  dropped: it may have restarted with an empty cache.
- The index runs under every policy when it is enabled. Conditions in a
  benchmark then cost the same, and the index can be checked against vLLM even
  under a policy that ignores it.

**Policy.** `prefix-aware` picks the worker with the longest match, with two
exceptions, both of which fall back to least-request:

- the match is shorter than `--affinity-min-match-bytes` (default 1024);
- that worker has at least `--affinity-load-gap` (default 8) more requests in
  flight than the least busy one.

Equal matches go to the less busy worker. The request log gives the reason
(`affinity`, `load` or `no_match`), and `/debug/workers` counts them.

**Baseline.** `prefix-hash` sends prompts with the same first
`--affinity-min-match-bytes` to the same worker, whatever its load. It needs
no memory, so it shows what the index adds.

**Order inside `pick()`.** Read the prompt, match, choose, record in the index,
reserve. Nothing awaits and the reservation stays last (0005).

**Amendment (Dec 22, 2026): how long to assume a prompt is cached.** What is
described above is now one setting of `--index-speculation`, called `lru`. It
stays the default and routes exactly as before. `in-flight` assumes a prompt is
cached only while a request with it runs, so it needs no size and forgets
nothing late. Alone it cannot follow a prefix between bursts. It is there to be
combined with cache events from vLLM (`docs/plans/kv-indexer.md`). `none` is the
control. `gateway/cacheview.py` hides the setting from the policies.

## Alternatives

- **Capacity read from each replica's `/metrics`.** One less flag, but the
  gateway would then depend on a scrape at startup. The Slurm job already knows
  the cache size and passes it.
- **Recording at the first byte.** Closer to when the cache is filled, but a
  burst on a new prefix would scatter.
- **A load gap in the style of SGLang's default (32).** With 16 running
  requests per replica the gap would never be reached.

## Consequences

- Predictions are approximate. The index does not know about generated tokens,
  blocks pinned by running requests, or bytes per token. All three make it
  expect more hits than vLLM finds once the cache is full. Benchmarks compare
  predicted and counted hits per replica and flag gaps over 5 points.
- The index looks only at the prompt. vLLM also separates its cache by LoRA
  adapter and by `cache_salt`, so requests that differ in those would look
  shared when they are not. We use neither.
- Affinity can overfill a replica. Up to the load gap, requests queue behind a
  full replica while the other has room.
- The longest match wins even when it is longer by one block, and a request that
  spills over ignores the second-best match. Weighing saved prefill against
  load is Week 4's cost-aware policy.
- Reading and hashing a 16 KB prompt took under 0.1 ms at p99 with 32 clients
  on a laptop. Both are bounded, because they run on the event loop.
