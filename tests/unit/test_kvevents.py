from __future__ import annotations

import re
import subprocess
import sys
from typing import Any

import msgspec
import pytest

from gateway.kvevents import Frame, NotABatch, apply_batch, read_batch, read_frames, write_frames
from gateway.kvindex import Prompt
from gateway.observed import ObservedIndex

LETTERS = {n: bytes([n]) for n in range(128)}  # one token per character


def index() -> ObservedIndex:
    ix = ObservedIndex(["a"], LETTERS)
    ix.trust("a", True)
    return ix


def matched(ix: ObservedIndex, text: str) -> int:
    """For a prompt that goes on after `text`."""
    return ix.match("a", Prompt(len(text) + 1, text=text.encode()))


def stored(text: str, parent: bytes | None = None, size: int = 2, **fields: Any) -> dict[str, Any]:
    """A BlockStored as vLLM 0.34.0 encodes it. A block's hash is its text so far."""
    before = parent or b""
    ends = range(size, len(text) + 1, size)
    return {
        "type": "BlockStored",
        "block_hashes": [before + text[:end].encode() for end in ends],
        "parent_block_hash": parent,
        "token_ids": list(text.encode()),
        "block_size": size,
        "lora_id": None,
        "medium": "GPU",
        "lora_name": None,
        "group_idx": 0,
    } | fields


def removed(*hashes: bytes, **fields: Any) -> dict[str, Any]:
    return {"type": "BlockRemoved", "block_hashes": list(hashes), "medium": "GPU", "group_idx": 0} | fields


def batch(*events: dict[str, Any], ts: float = 1.5, rank: int | None = 0) -> bytes:
    return msgspec.msgpack.encode([ts, list(events), rank])


def test_a_batch_is_applied_in_order() -> None:
    ix = index()
    apply_batch(ix, "a", batch(stored("aabbcc"), removed(b"aabbcc"), stored("dd", parent=b"aabb")))
    assert (matched(ix, "aabbccx"), matched(ix, "aabbddx")) == (4, 6)
    apply_batch(ix, "a", batch({"type": "AllBlocksCleared"}))
    assert matched(ix, "aabbcc") == 0
    assert read_batch(batch(ts=12.25)).published_at == 12.25


def test_hashes_can_be_numbers() -> None:
    ix = index()
    apply_batch(ix, "a", batch(stored("aabb", block_hashes=[2**63, 7])))
    assert matched(ix, "aabb") == 4
    apply_batch(ix, "a", batch(removed(block_hashes=[7])))
    assert matched(ix, "aabb") == 2


@pytest.mark.parametrize(
    "event",
    [
        stored("aabb", medium="CPU"),
        stored("aabb", medium="STORAGE"),
        stored("aabb", group_idx=1),
        stored("aabb", group_idx=2),
        stored("aabb", lookahead_token_ids=[[1], [2]]),
        stored("aabb", extra_keys=[["adapter"], ["adapter"]]),
        {"type": "SomethingNew", "field": 1},
    ],
    ids=["cpu-copy", "disk-copy", "other-group", "third-group", "lookahead", "lora", "unknown-event"],
)
def test_blocks_a_prompt_cannot_be_matched_to_are_left_out(event: dict[str, Any]) -> None:
    ix = index()
    apply_batch(ix, "a", batch(event))
    assert ix.snapshot("a")["blocks"] == 0


def test_evicting_a_copy_elsewhere_keeps_the_block_on_the_gpu() -> None:
    ix = index()
    apply_batch(ix, "a", batch(stored("aabb"), removed(b"aabb", medium="CPU"), removed(b"aabb", group_idx=1)))
    assert matched(ix, "aabb") == 4


def test_a_match_stops_at_a_block_with_extra_keys() -> None:
    """An image in the middle: the blocks before it match, the ones after it
    depend on the image."""
    ix = index()
    apply_batch(ix, "a", batch(stored("aabbccdd", extra_keys=[None, ["image"], None, None])))
    assert matched(ix, "aabbccdd") == 2
    assert matched(ix, "ccdd") == 0, "what follows the image is not the start of anything"


def test_fields_added_by_later_versions_are_ignored() -> None:
    ix = index()
    payload = msgspec.msgpack.encode([1.0, [stored("aabb", brand_new={"x": 1})], 0, "a new field of the batch"])
    apply_batch(ix, "a", payload)
    assert matched(ix, "aabb") == 4


SECRET = "ssecrett"


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\xc1",
        msgspec.msgpack.encode({"not": "an array"}),
        batch({"no": "type"}),
        batch(stored("aabb"), stored(SECRET, token_ids=list(b"ssec"))),
        batch(stored("aabb"), stored(SECRET, token_ids=list(SECRET.encode()) + [1, 2])),
        batch(stored("aabb"), stored(SECRET, token_ids=[[1, 2]] * 8)),
        batch(stored("aabb"), stored(SECRET, block_hashes=[["x"]] * 4)),
        batch(stored("aabb"), stored(SECRET, parent_block_hash=["x"])),
        batch(stored("aabb"), stored(SECRET, extra_keys=[None])),
        batch(stored("aabb"), stored(SECRET, block_size=0, token_ids=[])),
        batch(stored("aabb"), {"type": "BlockRemoved"}),
        batch(stored("aabb"), {"type": "BlockRemoved", "block_hashes": 5}),
        batch(stored("aabb"), {"type": "BlockRemoved", "block_hashes": [[1]]}),
        msgspec.msgpack.encode([1.0, SECRET, 0]),
        batch(stored("aabb"), stored(SECRET, extra_keys=msgspec.Raw(b"\x91" * 20_000 + b"\xc0"))),
    ],
)
def test_an_unreadable_batch_changes_nothing_and_its_error_quotes_nothing(payload: bytes) -> None:
    ix = index()
    with pytest.raises(NotABatch) as e:
        apply_batch(ix, "a", payload)
    assert ix.snapshot("a")["blocks"] == 0, "not even the good event before the bad one"
    assert re.fullmatch(r"not a batch of vLLM cache events \(\w+\)", str(e.value))
    assert e.value.__cause__ is None, "nor may a traceback show the original error"


def test_recorded_frames_replay_to_the_same_index(tmp_path) -> None:
    frames = [Frame("a", 0, 10.5, batch(stored("aabbcc"))), Frame("a", 1, 11.0, batch(removed(b"aabbcc")))]
    path = tmp_path / "frames.jsonl"
    write_frames(path, frames[:1])
    write_frames(path, frames[1:])
    assert list(read_frames(path)) == frames
    ix = index()
    for frame in read_frames(path):
        apply_batch(ix, frame.worker, frame.payload)
    assert matched(ix, "aabbcc") == 4


def test_a_printed_frame_or_batch_does_not_show_the_prompt() -> None:
    payload = batch(stored(SECRET))
    for text in (repr(Frame("a", 0, 1.0, payload)), repr(read_batch(payload))):
        assert SECRET not in text and str(ord("s")) not in text


def test_a_gateway_without_events_does_not_import_their_packages() -> None:
    code = "import sys, gateway.__main__; print(sorted({'zmq', 'msgspec'} & set(sys.modules)))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"
