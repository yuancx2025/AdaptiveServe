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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import msgspec

from gateway.observed import EngineHash, ObservedIndex


class _Batch(msgspec.Struct, array_like=True):
    ts: float  # Unix seconds, by the engine's clock
    events: list[dict[str, Any]]  # untyped, so fields and events added by later versions are no error


_decoder = msgspec.msgpack.Decoder(_Batch)

Change = Callable[[ObservedIndex, str], None]


def published_at(payload: bytes) -> float:
    return _decoder.decode(payload).ts


def read_batch(payload: bytes) -> list[Change]:
    """What a batch changes in a worker's tree, in order. Raises ValueError for
    a payload that is not a batch as we know it, before anything is changed."""
    try:
        changes: list[Change] = []
        for event in _decoder.decode(payload).events:
            changes += _changes(event)
        return changes
    except (msgspec.MsgspecError, KeyError, TypeError) as e:
        # Only the kind of error: its text can quote the payload.
        raise ValueError(f"not a batch of vLLM cache events ({type(e).__name__})") from None


def apply_batch(index: ObservedIndex, worker_id: str, payload: bytes) -> None:
    for change in read_batch(payload):
        change(index, worker_id)


def _changes(event: dict[str, Any]) -> Iterator[Change]:
    kind = event["type"]
    if kind == "AllBlocksCleared":
        yield lambda index, worker_id: index.clear(worker_id)
        return
    if kind not in ("BlockStored", "BlockRemoved"):
        return
    # Copies in CPU memory or on disk have events with the same hashes. Models
    # with several kinds of attention cache have a group for each. We follow
    # GPU memory and the first group, which is all that our models have.
    if event.get("medium") not in (None, "GPU") or event.get("group_idx") not in (None, 0):
        return
    hashes = event["block_hashes"]
    if kind == "BlockRemoved":
        yield lambda index, worker_id: index.remove(worker_id, hashes)
        return
    token_ids, size = event["token_ids"], event["block_size"]
    if len(token_ids) != len(hashes) * size:
        raise TypeError("token count")
    if event.get("lookahead_token_ids") is not None:
        return  # these hashes also cover tokens after the block, which a prompt may not share
    for start, end in _keyed_by_text(event.get("extra_keys"), len(hashes)):
        parent = hashes[start - 1] if start else event["parent_block_hash"]
        yield _store(hashes[start:end], parent, token_ids[start * size : end * size], size)


def _store(hashes: list[EngineHash], parent: EngineHash | None, token_ids: list[int], size: int) -> Change:
    return lambda index, worker_id: index.store(worker_id, hashes, parent, token_ids, size)


def _keyed_by_text(extra_keys: list[Any] | None, blocks: int) -> Iterator[tuple[int, int]]:
    """The runs of blocks whose hash covers only text. Extra keys stand for a
    LoRA adapter, a cache salt or an image: two prompts with the same text but
    another adapter share nothing. Leaving such a block out also puts the ones
    after it out of reach."""
    start = 0
    for n in range(blocks):
        if extra_keys is not None and extra_keys[n]:
            if start < n:
                yield start, n
            start = n + 1
    if start < blocks:
        yield start, blocks


# --- Recorded frames


@dataclass(frozen=True, slots=True)
class Frame:
    """One batch as it came off the wire."""

    worker: str
    seq: int  # counts the batches of one engine process, from 0
    received_at: float  # Unix seconds, by the clock of whoever recorded it
    payload: bytes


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
