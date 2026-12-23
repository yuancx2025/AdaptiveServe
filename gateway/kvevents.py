"""Keeps a gateway.observed index up to date from the KV-cache events vLLM publishes.

vLLM sends a numbered batch at the end of each engine step that stored or
evicted blocks (vllm/distributed/kv_events.py, read at v0.34.0). A batch is a
msgpack array: a timestamp, then a list of events, each a map with a "type".
Live batches come from a PUB socket, which drops what it cannot deliver. A
second socket replays the batches vLLM still holds, from any number on.

The payloads hold token IDs, which are the text of prompts. Never log them, and
keep recorded frames in runs/.

This module needs msgspec and pyzmq, which are not among the gateway's normal
dependencies (docs/decisions/0008-engine-cache-events.md). Import it only when
events are in use.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import msgspec
import zmq
import zmq.asyncio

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


def frame_line(frame: Frame) -> str:
    """As a line of JSON."""
    payload = base64.b64encode(frame.payload).decode()
    row = {"worker": frame.worker, "seq": frame.seq, "received_at": frame.received_at, "payload": payload}
    return json.dumps(row) + "\n"


def write_frames(path: str | Path, frames: Iterable[Frame]) -> None:
    """Appends to a file."""
    with open(path, "a") as f:
        f.writelines(map(frame_line, frames))


def read_frames(path: str | Path) -> Iterator[Frame]:
    with open(path) as f:
        for line in f:
            row = json.loads(line)
            yield Frame(row["worker"], row["seq"], row["received_at"], base64.b64decode(row["payload"]))


# --- Listening

_END_OF_REPLAY = -1
_LONGEST_RETRY = 60.0  # seconds
_TOO_MANY_LATE = 5  # with both addresses right, we saw at most 2 in a row


@dataclass(frozen=True)
class Endpoint:
    """Where one worker's engine publishes: its two ZeroMQ addresses."""

    events: str
    replay: str


@dataclass(frozen=True)
class Timing:
    """In seconds."""

    quiet: float = 1.0  # without a batch, ask whether we missed the last one
    answer: float = 2.0  # how long to wait for each part of a replay
    silence: float = 5.0  # without a word from the engine, stop believing what it said before
    retry: float = 1.0  # after a listener failed; doubles while it keeps failing
    startup: float = 5.0  # how long start() waits for the first replays


class EventFeed:
    """Listens to every worker. Call start() before serving traffic and
    aclose() at shutdown."""

    def __init__(
        self,
        index: ObservedIndex,
        endpoints: Mapping[str, Endpoint],
        timing: Timing = Timing(),
        log: logging.Logger | None = None,
        tap: Callable[[Frame], None] | None = None,
    ) -> None:
        """tap gets every batch that is applied, in order. After a failure it
        gets those that the engine still has again."""
        self.index = index
        self.timing = timing
        self.log = log or logging.getLogger("gateway.kvevents")
        self.tap = tap
        self._endpoints = dict(endpoints)
        self._context: zmq.asyncio.Context | None = None
        self._tasks: list[asyncio.Task[None]] = []

    async def start(self) -> None:
        """Returns once every worker's tree is complete, or after
        timing.startup. A worker that takes longer counts as empty until then."""
        self._context = zmq.asyncio.Context()
        listeners = [_Listener(self, self._context, i, e) for i, e in self._endpoints.items()]
        self._tasks = [asyncio.create_task(x.run(), name=f"kv-events-{x.worker_id}") for x in listeners]
        waiting = [asyncio.create_task(x.caught_up.wait()) for x in listeners]
        if waiting:
            _, late = await asyncio.wait(waiting, timeout=self.timing.startup)
            for task in late:
                task.cancel()

    async def aclose(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            # asyncio.wait, not await: see HealthMonitor.aclose().
            await asyncio.wait(self._tasks)
        if self._context is not None:
            self._context.destroy(linger=0)


class _Listener:
    """Follows one worker's stream.

    The engine numbers its batches from 0. As long as each number follows the
    last, the tree is what the engine has. Any doubt is settled in one way, by
    _catch_up(): ask for a replay that starts with the last batch we hold. If
    that batch comes back as it was, the same process is there and what follows
    fills the gap. If not, the engine was restarted. Until the answer is
    complete, the worker is not trusted."""

    def __init__(self, feed: EventFeed, context: zmq.asyncio.Context, worker_id: str, endpoint: Endpoint) -> None:
        self.worker_id = worker_id
        self.caught_up = asyncio.Event()
        self._index, self._timing, self._log, self._tap = feed.index, feed.timing, feed.log, feed.tap
        self._context, self._endpoint = context, endpoint
        self._next = 0  # the number of the batch to come
        self._last: bytes | None = None  # the batch before it, to recognize the process by
        self._last_at = 0.0  # when the engine published that one
        self._heard = time.monotonic()
        self._agreed = False  # the last check was answered
        self._silent = False  # we said in the log that it does not answer
        self._replays = self._failures = 0
        self._late = 0  # times in a row that only a replay brought what is new

    async def run(self) -> None:
        while True:
            try:
                await self._listen()
            except Exception as e:
                # An index that is no longer updated is worse than none.
                self._start_over()
                pause = min(self._timing.retry * 2**self._failures, _LONGEST_RETRY)
                self._failures = min(self._failures + 1, 10)  # more would only overflow
                # Others (a KeyError, say) can quote a token or a hash.
                error = str(e) if isinstance(e, NotABatch | zmq.ZMQError | OSError) else type(e).__name__
                self._log.error("cache event listener failed, starting again", extra=self._about(error=error))
                await asyncio.sleep(pause)

    async def _listen(self) -> None:
        """Returns when this connection no longer tells everything.

        It never reconnects by itself. So all it ever brings is from one engine
        process, and after a restart it is silent instead of misleading."""
        with self._socket(zmq.SUB) as events:
            events.set(zmq.RECONNECT_IVL, -1)
            events.subscribe(b"")
            events.connect(self._endpoint.events)
            await self._catch_up()
            while True:
                try:
                    async with asyncio.timeout(self._timing.quiet):
                        _, number, payload = await events.recv_multipart()
                except TimeoutError:
                    # Nothing happened, or the last batch was lost, or the
                    # engine hung up. Only asking can tell.
                    before = self._agreed, self._last
                    await self._catch_up()
                    if self._last != before[1]:
                        self._came_late()
                    if (self._agreed, self._last) != before:
                        return
                    continue
                seq, batch = int.from_bytes(number, "big"), read_batch(payload)
                await _breathe()
                newer = batch.published_at >= self._last_at
                if self._agreed and seq == self._next and newer:
                    self._apply(seq, payload, batch)
                    if self._late:
                        self._late = 0
                        self._index.note(self.worker_id, live=True)
                elif self._agreed and seq < self._next and batch.published_at <= self._last_at:
                    pass  # the replay brought it first
                else:
                    # We missed some. Or an old number comes with a new time,
                    # or the right number with an old one: this connection and
                    # the replay reached different processes.
                    self._index.trust(self.worker_id, False)
                    # If the last question was not answered, whoever answers the
                    # next one need not be who this connection reaches.
                    if not self._agreed or await self._catch_up():
                        return
                    if self._agreed and (seq >= self._next or batch.published_at > self._last_at):
                        self._came_late()  # whoever answered does not know this batch

    async def _catch_up(self) -> bool:
        """Whether that led to another engine process."""
        replaced = False
        while not await self._replay():
            replaced = True
            self._index.restarted(self.worker_id)
            self._start_over()
            self._log.warning("engine restarted, reading its cache events from the start", extra=self._about())
        return replaced

    async def _replay(self) -> bool:
        """Applies what we miss. False if another process answered."""
        self._replays += 1
        with self._socket(zmq.DEALER) as replay:
            replay.connect(self._endpoint.replay)
            await replay.send_multipart((b"", max(self._next - 1, 0).to_bytes(8, "big")))
            first = True
            while True:
                try:
                    async with asyncio.timeout(self._timing.answer):
                        _, _, number, payload = await replay.recv_multipart()
                except TimeoutError:
                    self._no_answer()
                    return True
                self._heard = time.monotonic()
                seq = int.from_bytes(number, "big", signed=True)
                await _breathe()
                if not first:
                    lost = seq > self._next
                elif self._last is None:
                    lost = seq > 0
                    self._index.note(self.worker_id, complete=True)
                elif seq == self._next - 1 and payload == self._last:
                    first = False
                    continue
                elif seq < self._next:
                    return False
                else:
                    lost = True
                first = False
                if lost:
                    # The engine does not have these any more. Blocks it stored
                    # then and still has stay unknown to us, and we cannot know
                    # what it evicted.
                    self._start_over()
                    self._index.note(self.worker_id, complete=False)
                    self._log.warning("cache events lost, the index is incomplete", extra=self._about(first=seq))
                if seq == _END_OF_REPLAY:
                    self._answered()
                    return True
                if seq >= self._next:
                    self._index.trust(self.worker_id, False)
                    self._apply(seq, payload, read_batch(payload))

    def _socket(self, kind: int) -> zmq.asyncio.Socket:
        socket = self._context.socket(kind)
        socket.set(zmq.LINGER, 0)  # never wait on close
        return socket

    def _apply(self, seq: int, payload: bytes, batch: Batch) -> None:
        batch.apply(self._index, self.worker_id)
        self._next, self._last, self._last_at = seq + 1, payload, batch.published_at
        self._heard = time.monotonic()
        self._index.note(self.worker_id, last_seq=seq, last_event_at=batch.published_at)
        if self._tap is not None:
            self._tap(Frame(self.worker_id, seq, time.time(), payload))

    def _start_over(self) -> None:
        self._agreed = False
        self._next, self._last, self._last_at = 0, None, 0.0
        self._index.note(self.worker_id, last_seq=None, last_event_at=None)
        self._index.trust(self.worker_id, False)
        self._index.clear(self.worker_id)

    def _answered(self) -> None:
        self._agreed, self._failures = True, 0
        self._index.trust(self.worker_id, True)
        self._index.note(self.worker_id, replays=self._replays, live=self._late < _TOO_MANY_LATE)
        self.caught_up.set()
        if self._silent:
            self._silent = False
            self._log.info("the engine answers again, its cache events count", extra=self._about())

    def _no_answer(self) -> None:
        self._agreed = False
        if time.monotonic() - self._heard <= self._timing.silence:
            return
        self._index.trust(self.worker_id, False)
        if not self._silent:
            self._silent = True
            self._log.warning("the engine does not replay its cache events, it counts as empty", extra=self._about())

    def _came_late(self) -> None:
        """Replays repair everything, so a connection that never brings anything
        would go unnoticed. The index is right then, but up to a second late."""
        self._late += 1
        if self._late == _TOO_MANY_LATE:
            text = "cache events come only with replays and so too late, are both addresses of this worker right?"
            self._log.warning(text, extra=self._about())

    def _about(self, **fields: Any) -> dict[str, Any]:
        """Log fields. Never a payload."""
        return {"fields": {"worker": self.worker_id, "generation": self._index.generation(self.worker_id), **fields}}


async def _breathe() -> None:
    """After each batch. A replay can hold thousands, each can be a whole long
    prompt, and receiving one that is already there does not suspend."""
    await asyncio.sleep(0)
