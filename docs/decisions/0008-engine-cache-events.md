# 0008: Listening to the engines' cache events

Status: accepted (Dec 22, 2026). Off by default. Whether it becomes the default
is decided by the measurements in `docs/plans/kv-indexer.md`.

## Context

The prefix index (0006) guesses what a replica has cached from the prompts it
was sent. It never hears about evictions, needs to be told the cache size, and
forgets everything when the gateway restarts.

vLLM can publish an event for every block it stores or evicts. 0006 ruled that
out because it seemed to need vLLM's tokenizer and block hashes in the gateway.
It needs neither. A store event carries the block's token IDs, and a table from
the model's `tokenizer.json` turns those into bytes.

## Decision

**The gateway may read each engine's event stream**, when it is started with one.
It still never tokenizes a prompt and never computes an engine hash.

**A tree per worker** (`gateway/observed.py`). A node is a block, named by the
engine's hash. The edge to it is labelled with the length and digest of the text
it stands for, so a prompt is matched by its bytes. An engine hash covers the
block and all before it, so a match can only follow a chain the engine has. It
ends before the last token, which an engine always computes. One match does a
bounded amount of work, because it runs on the event loop.

**Two new packages, `pyzmq` and `msgspec`,** in a dependency group of their own.
Only `gateway/kvevents.py` imports them, and only a gateway with an event feed
imports that. vLLM depends on both, so its environment already has them.

**When in doubt, a miss.** A false match sends a request to a replica that must
compute everything. A missed one costs at most the same prefill. So a worker
counts as empty while it is in doubt whether we missed something. If the engine no
longer has its oldest batches, the index goes on with what it knows and shows
`complete: false`. Blocks that a text
alone cannot identify are left out: LoRA adapters, cache salts and images. So are
requests that vLLM looks up in another way: with a cache salt, log-probabilities
of the prompt, or a truncated prompt.

**Second copies are counted, reports are not.** vLLM can cache a block twice and
evicts each copy with an event of its own. But any client can also make it
announce the blocks that a request reuses (`kv_cache_report_mode`), with events of
the same shape. Those start at the first block of a prompt, where real second
copies hardly ever do. So what starts there is never counted twice.

**Payloads are prompts.** Token IDs can be turned back into text. They are never
logged, recorded frames stay in `runs/`, and vLLM publishes on a socket file in
a private directory instead of its default, a port on every network interface.

## Alternatives

- **Keying blocks by a chained hash of their text.** Simpler, but it claimed too
  much in a random test: two tokenizations of one text could join into a chain
  the engine does not have.
- **One tree for all workers.** One walk would answer for every worker. With two
  workers, two walks take 0.16 ms at p99, and evictions stay simple.
- **Asking the engine.** vLLM has no way to list what is cached, only a replay of
  its last batches.

## Consequences

- The index depends on vLLM's event format. Unknown fields and event types are
  ignored; a batch that cannot be read makes the worker count as empty.
- vLLM needs a replay buffer (`buffer_steps`) of at least one batch, because the
  listener recognizes an engine by its last one.
- vLLM only listens on an `endpoint` that is `ipc://PATH` or `tcp://*:PORT`. With
  any other it connects, and no live event reaches the gateway.
- A gateway that starts after the replay buffer has rolled over cannot learn
  about blocks stored before it, which include the most used prefixes.
- **A match can be too long.** The engine compares tokens, and the same text can
  become other tokens in a new prompt: a cached block ends with "cat", and the
  new prompt says "category". That is nearly always one block. It can be more when
  a prompt repeats text that the model generated in unusual tokens.
- Text that the tokenizer rewrites first usually matches too short. Qwen3 does
  this to accents typed as separate characters.
- A request for a LoRA adapter matches the base model's blocks. Only the worker
  knows which model names are adapters. We use none (0006 has the same limit).
- Only models with one ordinary attention cache are supported, such as Qwen3-8B.
  Batches from a model with a sliding window can be unreadable.
