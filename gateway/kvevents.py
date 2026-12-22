"""Reads the KV-cache events vLLM publishes into a gateway.observed index.

vLLM sends a numbered batch at the end of each engine step that stored or
evicted blocks (vllm/distributed/kv_events.py, read at v0.34.0). A batch is a
msgpack array: a timestamp, then a list of events, each a map with a "type".

The payloads hold token IDs, which are the text of prompts. Never log them, and
keep recorded frames in runs/.

This module needs msgspec and pyzmq, which are not among the gateway's normal
dependencies (docs/decisions/0008-engine-cache-events.md). Import it only when
events are in use.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import msgspec

from gateway.observed import ObservedIndex


class _Event(msgspec.Struct):
    """The fields we read of any event. Others, and events of a kind we don't
    know, are no error: later versions add some."""

    type: str
    block_hashes: list[bytes | int] | None = None
    parent_block_hash: bytes | int | None = None
    token_ids: list[int] | None = None
    block_size: int = 0
    medium: str | None = None
    group_idx: int | None = None
    extra_keys: list[Any] | None = None
    lookahead_token_ids: list[Any] | None = None


class _Batch(msgspec.Struct, array_like=True):
    ts: float  # Unix seconds, by the engine's clock
    events: list[_Event]


_decoder = msgspec.msgpack.Decoder(_Batch)

Change = Callable[[ObservedIndex, str], None]


class NotABatch(ValueError):
    """The payload is not a batch as we know it. Names only the kind of error,
    because the text of the original one could quote the payload."""

    def __init__(self, error: Exception) -> None:
        super().__init__(f"not a batch of vLLM cache events ({type(error).__name__})")


@dataclass(frozen=True, slots=True)
class Batch:
    published_at: float  # Unix seconds, by the engine's clock
    changes: list[Change] = field(repr=False)  # to a worker's tree, in order

    def apply(self, index: ObservedIndex, worker_id: str) -> None:
        for change in self.changes:
            change(index, worker_id)


def read_batch(payload: bytes) -> Batch:
    """Raises NotABatch for anything it cannot read completely, so that a batch
    is applied whole or not at all."""
    try:
        batch = _decoder.decode(payload)
        return Batch(batch.ts, [change for event in batch.events for change in _changes(event)])
    except (msgspec.MsgspecError, RecursionError, _Malformed) as e:
        raise NotABatch(e) from None


def apply_batch(index: ObservedIndex, worker_id: str, payload: bytes) -> None:
    read_batch(payload).apply(index, worker_id)


class _Malformed(Exception):
    pass


def _changes(event: _Event) -> Iterator[Change]:
    if event.type == "AllBlocksCleared":
        yield lambda index, worker_id: index.clear(worker_id)
        return
    if event.type not in ("BlockStored", "BlockRemoved"):
        return
    # Copies in CPU memory or on disk have events with the same hashes. Models
    # with several kinds of attention cache have a group for each. We follow
    # GPU memory and the first group, which is all that our models have.
    if event.medium not in (None, "GPU") or event.group_idx not in (None, 0):
        return
    hashes = event.block_hashes
    if hashes is None:
        raise _Malformed
    if event.type == "BlockRemoved":
        yield lambda index, worker_id: index.remove(worker_id, hashes)
        return
    parent, token_ids, size, extra_keys = event.parent_block_hash, event.token_ids, event.block_size, event.extra_keys
    if token_ids is None or size < 1 or len(token_ids) != len(hashes) * size:
        raise _Malformed
    if extra_keys is not None and len(extra_keys) != len(hashes):
        raise _Malformed
    if event.lookahead_token_ids is not None:
        return  # these hashes also cover tokens after the block, which a prompt may not share
    # A block with extra keys belongs to a LoRA adapter, a cache salt or an
    # image: a prompt with the same text need not share it. Leaving it out puts
    # everything after it out of reach, so those can be left out as well.
    n = next((n for n, keys in enumerate(extra_keys or ()) if keys), len(hashes))
    yield lambda index, worker_id: index.store(worker_id, hashes[:n], parent, token_ids[: n * size], size)


# --- Recorded frames


@dataclass(frozen=True, slots=True)
class Frame:
    """One batch as it came off the wire."""

    worker: str
    seq: int  # counts the batches of one engine process, from 0
    received_at: float  # Unix seconds, by the clock of whoever recorded it
    payload: bytes = field(repr=False)


def write_frames(path: str | Path, frames: Iterable[Frame]) -> None:
    """Appends to a file of JSON lines."""
    with open(path, "a") as f:
        for frame in frames:
            payload = base64.b64encode(frame.payload).decode()
            row = {"worker": frame.worker, "seq": frame.seq, "received_at": frame.received_at, "payload": payload}
            f.write(json.dumps(row) + "\n")


def read_frames(path: str | Path) -> Iterator[Frame]:
    with open(path) as f:
        for line in f:
            row = json.loads(line)
            yield Frame(row["worker"], row["seq"], row["received_at"], base64.b64decode(row["payload"]))
