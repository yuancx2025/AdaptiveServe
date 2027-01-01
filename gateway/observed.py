"""What each worker's engine says it has in its KV cache.

vLLM can publish an event for every block it stores or evicts. This keeps the
blocks of each worker as a tree and answers how much of a prompt they cover.

A node is a block, named by the engine's own hash of it. The edge that leads
there is labelled with the length and a digest of the text the block stands
for, so a prompt is matched by its bytes: the gateway never tokenizes a prompt
and never computes an engine hash. An engine hash covers the block and
everything before it, so a match can only follow a chain the engine has.

The engine may still not use that chain. It compares tokens, and the same text
can become other tokens: "cat" ends a cached block, but the new prompt goes on
to say "category". Such a match is too long, nearly always by one block.

The events come from outside (gateway.kvevents). There is no I/O here. Like the
registry, this is touched only on the event loop and nothing awaits. The digests
are never logged.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gateway.kvindex import Prompt

EngineHash = bytes | int  # vLLM sends either, depending on its configuration

# match() runs on the event loop, and a prompt built for it (say, long runs of
# spaces, cached in thousands of different tokenizations) could keep it busy
# for many milliseconds. Past either limit it settles for what it has found.
# Ordinary prompts of MAX_INDEXED_BYTES need a quarter of each at most.
MAX_MATCH_STEPS = 8192
MAX_MATCH_HASHED_BYTES = 1 << 20


@dataclass(slots=True)
class _Block:
    parent: EngineHash | None = field(repr=False)
    length: int  # of its text, in bytes
    digest: bytes = field(repr=False)
    copies: int = 1  # the engine can cache a block twice, and evicts each copy on its own


@dataclass(slots=True)
class _Worker:
    blocks: dict[EngineHash, _Block] = field(default_factory=dict)
    # parent -> length of the text -> digest of the text -> blocks. Nearly
    # always one block, but a text can be tokenized in more than one way. The
    # innermost dict is a set that keeps its order.
    children: dict[EngineHash | None, dict[int, dict[bytes, dict[EngineHash, None]]]] = field(default_factory=dict)
    generation: int = 0
    trusted: bool = False
    notes: dict[str, Any] = field(default_factory=dict)


class ObservedIndex:
    """One tree of cached blocks per worker."""

    def __init__(self, worker_ids: Iterable[str], token_bytes: Mapping[int, bytes]) -> None:
        self._token_bytes = token_bytes
        self._workers = {i: _Worker() for i in worker_ids}

    def match(self, worker_id: str, prompt: Prompt) -> int:
        """How many leading bytes of the prompt's text the worker has cached.
        0 while the worker is not trusted. Never the whole prompt: an engine
        always computes the last token, so it never reuses the block with it."""
        worker = self._workers[worker_id]
        if not worker.trusted:
            return 0
        text, best = prompt.text, 0
        limit = min(len(text), prompt.size - 1)
        steps, hashed = 0, 0
        todo: list[tuple[EngineHash | None, int]] = [(None, 0)]
        while todo and steps < MAX_MATCH_STEPS and hashed < MAX_MATCH_HASHED_BYTES:
            block, start = todo.pop()
            best = max(best, start)
            by_length = worker.children.get(block)
            if by_length is None:
                continue
            # One pass over the text for all lengths: shortest first, each
            # adding to the digest of the one before.
            digest, end = hashlib.blake2b(digest_size=16), start
            for length in sorted(by_length):
                if start + length > limit:
                    break
                digest.update(text[end : start + length])
                end = start + length
                steps += 1
                todo += [(child, end) for child in by_length[length].get(digest.digest(), ())]
            hashed += end - start
        return best

    def store(
        self,
        worker_id: str,
        hashes: Sequence[EngineHash],
        parent: EngineHash | None,
        token_ids: Sequence[int],
        block_size: int,
    ) -> None:
        """The worker cached these blocks, each the parent of the next.

        A block whose parent is unknown is kept: it counts once the parent is
        stored too. A block with a token that stands for no bytes is left out,
        and so nothing after it can match.

        A block that is announced again is normally a second copy. But a client
        can ask vLLM to announce the blocks its request reuses
        (kv_cache_report_mode), and those are no copies: counting them would
        keep a block here for good after its eviction. Such a report always
        starts at the root, where second copies hardly ever do. So what starts
        there is never counted twice, and at worst we forget a copy."""
        worker = self._workers[worker_id]
        copies = 0 if parent is None else 1
        for n, block_hash in enumerate(hashes):
            known = worker.blocks.get(block_hash)
            if known is not None:
                known.copies += copies
            else:
                tokens = token_ids[n * block_size : (n + 1) * block_size]
                try:
                    text = b"".join([self._token_bytes[t] for t in tokens])
                except KeyError:
                    pass
                else:
                    block = _Block(parent, len(text), hashlib.blake2b(text, digest_size=16).digest())
                    worker.blocks[block_hash] = block
                    by_digest = worker.children.setdefault(parent, {}).setdefault(block.length, {})
                    by_digest.setdefault(block.digest, {})[block_hash] = None
            parent = block_hash

    def remove(self, worker_id: str, hashes: Iterable[EngineHash]) -> None:
        """The worker evicted one copy of each of these blocks. The blocks after
        an evicted one stay, out of reach until it is stored again."""
        worker = self._workers[worker_id]
        for block_hash in hashes:
            block = worker.blocks.get(block_hash)
            if block is None:
                continue  # left out by store(), or stored before we listened
            block.copies -= 1
            if block.copies:
                continue
            del worker.blocks[block_hash]
            by_length = worker.children[block.parent]
            by_digest = by_length[block.length]
            del by_digest[block.digest][block_hash]
            # Drop what is now empty, or the index would grow with every
            # prompt ever seen.
            if not by_digest[block.digest]:
                del by_digest[block.digest]
            if not by_digest:
                del by_length[block.length]
            if not by_length:
                del worker.children[block.parent]

    def clear(self, worker_id: str) -> None:
        """The worker's cache is empty, or nothing known about it holds."""
        worker = self._workers[worker_id]
        worker.blocks, worker.children = {}, {}

    def restarted(self, worker_id: str) -> None:
        """Another engine process answers for this worker. Whatever was cached
        or assumed about the old one is void: see generation()."""
        self.clear(worker_id)
        self._workers[worker_id].notes.clear()
        self._workers[worker_id].generation += 1

    def generation(self, worker_id: str) -> int:
        """Counts the engine processes seen behind this worker. What was noted
        under an older number is about a cache that no longer exists."""
        return self._workers[worker_id].generation

    def trust(self, worker_id: str, trusted: bool) -> None:
        """Whether we have heard everything the engine still had to tell. While
        that is in doubt, match() answers 0. What it no longer had when we asked
        is another matter: then the tree is right, but not complete."""
        self._workers[worker_id].trusted = trusted

    def note(self, worker_id: str, **notes: Any) -> None:
        """What whoever feeds this index wants /debug/workers to show."""
        self._workers[worker_id].notes.update(notes)

    def snapshot(self, worker_id: str) -> dict[str, Any]:
        worker = self._workers[worker_id]
        return {
            "blocks": len(worker.blocks),
            "generation": worker.generation,
            "trusted": worker.trusted,
            **worker.notes,
        }


def _byte_level_alphabet() -> dict[str, int]:
    """The characters byte-level tokenizers write bytes as (GPT-2's table):
    printable ones stand for themselves, the other 68 for U+0100 onwards."""
    printable = [*range(ord("!"), ord("~") + 1), *range(ord("¡"), ord("¬") + 1), *range(ord("®"), ord("ÿ") + 1)]
    others = [b for b in range(256) if b not in printable]
    return {chr(b): b for b in printable} | {chr(256 + n): b for n, b in enumerate(others)}


def load_token_bytes(path: str | Path) -> dict[int, bytes]:
    """The bytes each token ID stands for, from a model's tokenizer.json.

    Raises ValueError for a tokenizer whose tokens cannot be matched against a
    prompt's bytes. That is better than an index that never matches anything."""
    try:
        spec = json.loads(Path(path).read_bytes())
        vocab, added = spec["model"]["vocab"], spec.get("added_tokens") or []
        steps = {name: _flatten(spec.get(name)) for name in ("decoder", "pre_tokenizer", "post_processor")}
        if not isinstance(vocab, dict) or not any(s["type"] == "ByteLevel" for s in steps["decoder"]):
            raise ValueError("its tokens do not stand for bytes (no ByteLevel decoder)")
        if any(s["type"] == "ByteLevel" and s.get("add_prefix_space") for s in steps["pre_tokenizer"]):
            raise ValueError("it adds a space in front of every prompt")
        for step in steps["post_processor"]:
            if step["type"] == "TemplateProcessing" and "SpecialToken" in (step.get("single") or [{}])[0]:
                raise ValueError("it adds a start token to every prompt")
        alphabet = _byte_level_alphabet()
        table = {
            i: bytes(alphabet[c] for c in token) for token, i in vocab.items() if all(c in alphabet for c in token)
        }
        # Special tokens such as <|im_end|> are written as they are.
        table.update({t["id"]: t["content"].encode() for t in added})
    except (OSError, KeyError, TypeError, AttributeError, UnicodeError, json.JSONDecodeError) as e:
        raise ValueError(f"cannot read the tokenizer {path}: {type(e).__name__}: {e}") from e
    except ValueError as e:
        raise ValueError(f"cannot use the tokenizer {path}: {e}") from None
    return table


def _flatten(step: Any) -> list[dict[str, Any]]:
    """A tokenizer.json step as a list: a Sequence holds several."""
    if step is None:
        return []
    for key in ("decoders", "pretokenizers", "processors"):
        if key in step:
            return [s for part in step[key] for s in _flatten(part)]
    return [step]
