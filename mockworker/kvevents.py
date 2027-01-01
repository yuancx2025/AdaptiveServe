"""Publishes the mock's cache events as vLLM 0.34.0 does.

This follows ZmqEventPublisher in vllm/distributed/kv_events.py. A thread owns
two sockets. PUB sends each batch as (topic, number, payload): an empty topic,
8 bytes that count from 0 in each process, and a msgpack array of the time, the
events and rank 0. ROUTER answers a request for "everything from number N" with
the batches still in a buffer of limited size, then an end marker, number -1.
Like vLLM, an idle publisher looks for replay requests every 100 ms.

A batch can be lost, delayed or repeated on purpose: see Faults.

This module needs pyzmq and msgspec, like gateway.kvevents. Import it only when
events are in use. The payloads are the text of prompts, so never log them.
"""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, fields
from typing import Any

import msgspec
import zmq

_POLL_SECONDS = 0.1
_LIVE_QUEUE = 100_000  # batches held for a slow subscriber before PUB drops them, vLLM's default
_END_OF_REPLAY = (-1).to_bytes(8, "big", signed=True)
_LINGER_MS = 500  # for the last batches to leave the sockets, more than enough on one machine
_MOST = 1_000_000  # for every fault. As a delay it is 17 minutes


@dataclass
class Faults:
    """What goes wrong on purpose. It applies to batches published from now on."""

    lose: int = 0  # so many batches are not sent live, but they can be replayed
    repeat: int = 0  # so many batches, after the lost ones, are sent live twice, with the same number
    delay_ms: int = 0  # each batch gets its number and is sent this much later, until set back to 0

    def update(self, changes: Any) -> None:
        """Sets the named faults and keeps the others. Raises ValueError for
        anything but an object of known names and whole numbers up to _MOST."""
        names = {f.name for f in fields(self)}
        if not isinstance(changes, dict) or not changes.keys() <= names:
            raise ValueError(f"want an object with any of {', '.join(sorted(names))}")
        if any(type(v) is not int or not 0 <= v <= _MOST for v in changes.values()):
            raise ValueError(f"want whole numbers from 0 to {_MOST}")
        for name, value in changes.items():
            setattr(self, name, value)


@dataclass(frozen=True, slots=True)
class _Batch:
    ts: float
    events: list[dict[str, Any]]
    copies: int  # to send live
    due: float  # when to send it, on the monotonic clock


class Publisher:
    """Starts on creation. publish() and faults belong to one thread, the event loop's."""

    def __init__(self, address: str, replay_address: str = "", buffer_steps: int = 10_000) -> None:
        if not address.startswith(("ipc://", "tcp://*:")):
            # vLLM connects to any other address instead of listening on it,
            # and then nothing arrives and nothing fails.
            raise ValueError(f"cannot publish on {address!r}: use ipc://PATH or tcp://*:PORT")
        self.faults = Faults()
        self._queue: queue.SimpleQueue[_Batch | None] = queue.SimpleQueue()
        self._buffer: deque[tuple[int, bytes]] = deque(maxlen=buffer_steps)
        self._closing = threading.Event()
        # A context of its own, because ending it waits until the addresses
        # are free. Another publisher can then use them at once.
        self._context = zmq.Context()
        self._live = self._listen(zmq.PUB, _LIVE_QUEUE, address)
        # Room for a full replay and its end marker, twice, as in vLLM.
        self._replay = self._listen(zmq.ROUTER, 2 * (buffer_steps + 1), replay_address) if replay_address else None
        self._thread = threading.Thread(target=self._run, daemon=True, name="kv-events")
        self._thread.start()

    def _listen(self, kind: int, queue_limit: int, address: str) -> zmq.Socket:
        socket = self._context.socket(kind)
        socket.setsockopt(zmq.SNDHWM, queue_limit)
        try:
            socket.bind(address)
        except zmq.ZMQError as e:
            self._context.destroy(linger=0)
            raise ValueError(f"cannot listen on {address!r}: {e}") from None
        return socket

    def publish(self, events: list[dict[str, Any]]) -> None:
        """Sends the events as one batch. Never blocks. After close() it does nothing."""
        copies, faults = 1, self.faults
        if faults.lose:
            faults.lose -= 1
            copies = 0
        elif faults.repeat:
            faults.repeat -= 1
            copies = 2
        self._queue.put(_Batch(time.time(), events, copies, time.monotonic() + faults.delay_ms / 1000))

    @property
    def closed(self) -> bool:
        return self._closing.is_set()

    def close(self) -> None:
        """Sends what is still waiting, without its delay, and frees both
        addresses. Takes up to half a second if a listener does not read."""
        self._closing.set()
        self._queue.put(None)
        self._thread.join()

    def _run(self) -> None:
        encoder, number, batch = msgspec.msgpack.Encoder(), 0, None
        while True:
            if self._replay is not None and self._replay.poll(0):
                self._answer(self._replay)
            if batch is None:
                try:
                    batch = self._queue.get(timeout=_POLL_SECONDS)
                except queue.Empty:
                    continue
                if batch is None:
                    break
            early = batch.due - time.monotonic()
            if early > 0 and not self._closing.wait(min(early, _POLL_SECONDS)):
                continue  # keep answering replays in the meantime
            payload = encoder.encode([batch.ts, batch.events, 0])
            for _ in range(batch.copies):
                self._live.send_multipart((b"", number.to_bytes(8, "big"), payload))
            self._buffer.append((number, payload))
            number, batch = number + 1, None
        # Without a linger this drops what the sockets have not written yet.
        self._context.destroy(linger=_LINGER_MS)

    def _answer(self, replay: zmq.Socket) -> None:
        request = replay.recv_multipart()
        if len(request) != 3:
            return  # vLLM ignores these too
        client, _, wanted = request
        start = int.from_bytes(wanted, "big")
        for number, payload in self._buffer:
            if number >= start:
                replay.send_multipart((client, b"", b"", number.to_bytes(8, "big"), payload))
        replay.send_multipart((client, b"", b"", _END_OF_REPLAY, b""))
