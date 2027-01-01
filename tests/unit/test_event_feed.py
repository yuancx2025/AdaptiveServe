"""The listener against a scripted engine: cases that a well-behaved one, or the
mock (tests/e2e/test_cache_events.py), does not produce on demand."""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import httpx
import msgspec
import pytest
import zmq
import zmq.asyncio

from benchmarks import event_recorder
from benchmarks.event_recorder import record
from gateway.app import build_app
from gateway.kvevents import Endpoint, EventFeed, Frame, Timing, read_frames
from gateway.observed import ObservedIndex
from gateway.proxy import Config, Proxy, StaticPicker, Worker
from tests.conftest import ChunksPerStep, running

LETTERS = {n: bytes([n]) for n in range(128)}
CALM = Timing(quiet=30, answer=1, silence=30, retry=0.05, startup=2)  # nothing happens unless a batch causes it


def batch(ts: float, *blocks: str) -> bytes:
    """Stores one-letter blocks, each the start of a prompt."""
    hashes = [b.encode() for b in blocks]
    stores = [
        {"type": "BlockStored", "block_hashes": [h], "parent_block_hash": None, "token_ids": list(h), "block_size": 1}
        for h in hashes
    ]
    return msgspec.msgpack.encode([ts, stores, 0])


class ScriptedEngine:
    """Sends exactly what it is told to, and replays what is in its buffer."""

    def __init__(self, directory: str) -> None:
        self.directory = directory
        self.endpoint = Endpoint(f"ipc://{directory}/e", f"ipc://{directory}/r")
        self.buffer: list[tuple[int, bytes]] = []
        self.asked: list[int] = []
        self.answers = True
        self.ready = asyncio.Event()  # clear it to keep a replay waiting
        self.ready.set()

    async def run(self) -> None:
        with zmq.asyncio.Context() as context, context.socket(zmq.PUB) as self.live, context.socket(zmq.ROUTER) as r:
            for socket, address in ((self.live, self.endpoint.events), (r, self.endpoint.replay)):
                socket.set(zmq.LINGER, 0)
                socket.set(zmq.SNDHWM, 0)
                socket.bind(address)
            while True:
                client, _, start = await r.recv_multipart()
                self.asked.append(int.from_bytes(start, "big"))
                await self.ready.wait()
                if not self.answers:
                    continue
                for n, (seq, payload) in enumerate(self.buffer):
                    if seq >= self.asked[-1]:
                        await r.send_multipart((client, b"", b"", seq.to_bytes(8, "big"), payload))
                    # Sending does not suspend. In chunks, so that the listener finds many waiting.
                    if n % 50 == 49:
                        await asyncio.sleep(0)
                await r.send_multipart((client, b"", b"", (-1).to_bytes(8, "big", signed=True), b""))

    async def send(self, seq: int, payload: bytes) -> None:
        await self.live.send_multipart((b"", seq.to_bytes(8, "big"), payload))


@asynccontextmanager
async def listening(
    timing: Timing = CALM, tap: Callable[[Frame], None] | None = None, buffer: list[tuple[int, bytes]] | None = None
) -> AsyncIterator[tuple[ScriptedEngine, ObservedIndex, EventFeed]]:
    with tempfile.TemporaryDirectory(prefix="kv", dir="/tmp") as directory:
        engine = ScriptedEngine(directory)
        engine.buffer = buffer or []
        task = engine.task = asyncio.create_task(engine.run())
        index = ObservedIndex(["a"], LETTERS)
        feed = EventFeed(index, {"a": engine.endpoint}, timing, tap=tap)
        try:
            await feed.start()
            yield engine, index, feed
        finally:
            await feed.aclose()
            task.cancel()
            await asyncio.wait([task])


async def until(cond: Callable[[], bool], timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.005)


def blocks(index: ObservedIndex) -> set:
    return set(index._workers["a"].blocks)


def test_batches_in_order_are_applied_without_asking() -> None:
    async def scenario() -> None:
        async with listening(buffer=[(0, batch(10, "a"))]) as (engine, index, _):
            assert blocks(index) == {b"a"} and engine.asked == [0]
            await engine.send(1, batch(11, "b"))
            await engine.send(2, batch(12, "c"))
            await until(lambda: blocks(index) == {b"a", b"b", b"c"})
            assert engine.asked == [0]

    asyncio.run(scenario())


def test_a_batch_that_the_replay_brought_first_is_skipped() -> None:
    async def scenario() -> None:
        async with listening(buffer=[(0, batch(10, "a")), (1, batch(11, "b"))]) as (engine, index, _):
            for seq, payload in engine.buffer:
                await engine.send(seq, payload)
            await engine.send(2, batch(12, "c"))
            await until(lambda: blocks(index) == {b"a", b"b", b"c"})
            assert engine.asked == [0] and index.generation("a") == 0

    asyncio.run(scenario())


def test_the_right_number_with_an_old_time_is_not_taken_for_granted() -> None:
    """The engine was replaced and the replay of the new one is in. Then comes
    a batch of the old one that was still waiting in the socket, and its number
    happens to be the next one."""

    async def scenario() -> None:
        async with listening(buffer=[(0, batch(50, "a"))]) as (engine, index, _):
            await engine.send(1, batch(20, "x"))
            await until(lambda: len(engine.asked) == 2)
            assert engine.asked == [0, 0], "it asks from the last batch it has"
            engine.buffer.append((1, batch(51, "b")))
            await engine.send(*engine.buffer[-1])
            await until(lambda: blocks(index) == {b"a", b"b"})
            assert index.generation("a") == 0 and index.snapshot("a")["trusted"]

    asyncio.run(scenario())


def test_an_old_number_with_a_new_time_is_another_process() -> None:
    async def scenario() -> None:
        async with listening(buffer=[(n, batch(10 + n, "abcd"[n])) for n in range(4)]) as (engine, index, _):
            engine.buffer = [(n, batch(50 + n, "xyz"[n])) for n in range(3)]
            await engine.send(*engine.buffer[2])
            await until(lambda: index.generation("a") == 1 and index.snapshot("a")["trusted"])
            assert blocks(index) == {b"x", b"y", b"z"}

    asyncio.run(scenario())


def test_a_worker_has_nothing_while_its_batches_are_in_doubt() -> None:
    async def scenario() -> None:
        async with listening(buffer=[(0, batch(10, "a"))]) as (engine, index, _):
            engine.answers = False
            await engine.send(5, batch(15, "f"))
            await until(lambda: len(engine.asked) == 2)
            assert not index.snapshot("a")["trusted"] and blocks(index) == {b"a"}
            engine.answers = True
            engine.buffer += [(n, batch(10 + n, "abcdef"[n])) for n in range(1, 7 - 1)]
            await engine.send(5, batch(15, "f"))
            await until(lambda: index.snapshot("a")["trusted"])
            assert blocks(index) == {b"a", b"b", b"c", b"d", b"e", b"f"}

    asyncio.run(scenario())


def test_after_an_unanswered_question_the_next_number_proves_nothing() -> None:
    """The engine was replaced while it did not answer, and the first batch we
    hear from the new one has just the number we expect."""

    async def scenario() -> None:
        impatient = Timing(quiet=0.1, answer=0.1, silence=30, retry=0.05, startup=2)
        async with listening(impatient, buffer=[(0, batch(10, "a"))]) as (engine, index, _):
            engine.answers = False
            await until(lambda: len(engine.asked) >= 3)
            engine.buffer = [(0, batch(50, "x")), (1, batch(51, "y"))]
            engine.answers = True
            await engine.send(*engine.buffer[1])
            await until(lambda: index.generation("a") == 1 and index.snapshot("a")["trusted"])
            assert blocks(index) == {b"x", b"y"}

    asyncio.run(scenario())


def test_a_gap_that_cannot_be_filled_voids_what_was_known() -> None:
    """The lost batches may have evicted it."""

    async def scenario() -> None:
        async with listening(buffer=[(0, batch(10, "a"))]) as (engine, index, _):
            engine.buffer = [(7, batch(17, "h")), (8, batch(18, "i"))]
            await engine.send(*engine.buffer[1])
            await until(lambda: index.snapshot("a").get("last_seq") == 8 and index.snapshot("a")["trusted"])
            assert blocks(index) == {b"h", b"i"}
            assert index.snapshot("a")["complete"] is False and index.generation("a") == 0

    asyncio.run(scenario())


def test_live_batches_wait_for_a_slow_replay() -> None:
    """3,000 of them: more than the 1,000 that one ZeroMQ socket keeps, but the
    engine's side keeps the rest."""

    async def scenario() -> None:
        with tempfile.TemporaryDirectory(prefix="kv", dir="/tmp") as directory:
            engine = ScriptedEngine(directory)
            engine.ready.clear()
            task, index = asyncio.create_task(engine.run()), ObservedIndex(["a"], LETTERS)
            feed = EventFeed(index, {"a": engine.endpoint}, Timing(quiet=30, answer=10, startup=10))
            start = asyncio.create_task(feed.start())
            await until(lambda: bool(engine.asked))
            for n in range(3000):
                await engine.send(n, batch(10 + n, "a"))
                await asyncio.sleep(0)
            await asyncio.sleep(0.3)
            engine.ready.set()
            await start
            await until(lambda: index.snapshot("a").get("last_seq") == 2999)
            assert engine.asked == [0], "none was missing"
            await feed.aclose()
            task.cancel()
            await asyncio.wait([task])

    asyncio.run(scenario())


def test_other_errors_are_named_without_their_text(caplog, monkeypatch) -> None:
    async def scenario() -> None:
        async with listening(buffer=[(0, batch(10, "a"))]) as (engine, index, _):

            def fail(*args: object) -> None:
                raise KeyError("a secret prompt")

            monkeypatch.setattr(index, "store", fail)
            await engine.send(1, batch(11, "b"))
            await until(lambda: any("listener failed" in r.getMessage() for r in caplog.records))
            assert blocks(index) == set(), "the batch may have been applied in part"

    asyncio.run(scenario())
    assert {r.fields.get("error") for r in caplog.records if "failed" in r.getMessage()} == {"KeyError"}


async def replace(engine: ScriptedEngine, old: asyncio.Task[None], buffer: list[tuple[int, bytes]]) -> ScriptedEngine:
    """Another engine process at the same addresses."""
    old.cancel()
    await asyncio.wait([old])
    new = ScriptedEngine(engine.directory)
    new.buffer = buffer
    return new


def test_a_quick_restart_is_found_even_if_the_next_number_fits() -> None:
    """The new process is there before any check went unanswered, and goes on
    with just the number we expect. The old connection must not bring it."""

    async def scenario() -> None:
        quick = Timing(quiet=0.2, answer=1, startup=2)
        async with listening(quick, buffer=[(n, batch(10 + n, "abc"[n])) for n in range(3)]) as (engine, index, _):
            new = await replace(engine, engine.task, [(n, batch(50 + n, "wxyz"[n])) for n in range(4)])
            task = asyncio.create_task(new.run())
            async with asyncio.timeout(3):
                while index.generation("a") == 0:
                    await asyncio.sleep(0.02)
                    await new.send(*new.buffer[3])
            await until(lambda: index.snapshot("a")["trusted"])
            assert blocks(index) == {b"w", b"x", b"y", b"z"}
            task.cancel()
            await asyncio.wait([task])

    asyncio.run(scenario())


def test_an_engine_that_comes_up_later_is_heard() -> None:
    """The first connection found nobody and does not try again. A batch that
    only a check finds is the sign to open a new one."""

    async def scenario() -> None:
        with tempfile.TemporaryDirectory(prefix="kv", dir="/tmp") as directory:
            engine, index = ScriptedEngine(directory), ObservedIndex(["a"], LETTERS)
            quick = Timing(quiet=0.05, answer=0.2, startup=0.1)
            feed = EventFeed(index, {"a": engine.endpoint}, quick)
            await feed.start()
            engine.buffer = [(0, batch(50, "x"))]
            task = asyncio.create_task(engine.run())
            await until(lambda: blocks(index) == {b"x"} and index.snapshot("a")["trusted"])
            engine.buffer.append((1, batch(51, "y")))
            await until(lambda: b"y" in blocks(index))
            async with asyncio.timeout(3):
                while b"z" not in blocks(index):
                    await engine.send(2, batch(52, "z"))  # in no replay
                    await asyncio.sleep(0.02)
            await feed.aclose()
            task.cancel()
            await asyncio.wait([task])

    asyncio.run(scenario())


def test_after_a_restart_it_hears_the_new_process_and_not_the_old_one() -> None:
    """A leftover engine still holds the connection when another one takes over
    its addresses. The batch that proves it is in no replay."""

    async def scenario() -> None:
        async with listening(Timing(quiet=0.1, answer=1, startup=2), buffer=[(0, batch(10, "a"))]) as (old, index, _):
            new = ScriptedEngine(old.directory)
            new.buffer = [(0, batch(50, "x"))]
            task = asyncio.create_task(new.run())
            await until(lambda: index.generation("a") == 1 and index.snapshot("a")["trusted"])
            async with asyncio.timeout(3):
                while b"y" not in blocks(index):
                    await new.send(1, batch(51, "y"))
                    await asyncio.sleep(0.02)
            task.cancel()
            await asyncio.wait([task])

    asyncio.run(scenario())


def test_an_old_engine_that_lives_on_is_not_mixed_with_the_new_one() -> None:
    """The first question reached nobody. The second one reaches another process
    than the connection does, and the old one goes on with the number we expect."""

    async def scenario() -> None:
        with tempfile.TemporaryDirectory(prefix="kv", dir="/tmp") as directory:
            old, index = ScriptedEngine(directory), ObservedIndex(["a"], LETTERS)
            old.answers = False
            tasks = [asyncio.create_task(old.run())]
            feed = EventFeed(index, {"a": old.endpoint}, Timing(quiet=30, answer=0.3, startup=0.1))
            await feed.start()
            new = ScriptedEngine(directory)
            new.buffer = [(0, batch(50, "x")), (1, batch(51, "y"))]
            tasks.append(asyncio.create_task(new.run()))
            await until(lambda: old.asked == [0])
            await asyncio.sleep(0.4)  # until it has given up on the answer
            await old.send(1, batch(60, "a"))
            await until(lambda: index.snapshot("a")["trusted"])
            await old.send(2, batch(61, "b"))
            await asyncio.sleep(0.1)
            assert blocks(index) == {b"x", b"y"}
            await feed.aclose()
            for task in tasks:
                task.cancel()
            await asyncio.wait(tasks)

    asyncio.run(scenario())


def warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "gateway.kvevents"]


def test_batches_that_only_replays_bring_are_reported_once(caplog) -> None:
    """The first address is wrong. Everything arrives, but late, so the feed
    would look healthy. One live batch is enough to end the alarm."""

    async def scenario() -> None:
        quick = Timing(quiet=0.03, answer=1, startup=2)
        async with listening(quick, buffer=[(0, batch(10, "a"))]) as (engine, index, _):
            assert index.snapshot("a")["live"] is True
            for n in range(1, 12):
                engine.buffer.append((n, batch(10 + n, "a")))
                await until(lambda n=n: index.snapshot("a")["last_seq"] == n)
                assert not (n < 5 and warnings(caplog)), "a lost batch now and then is normal"
            assert index.snapshot("a")["live"] is False
            async with asyncio.timeout(3):
                while index.snapshot("a")["live"] is False:
                    await engine.send(12, batch(22, "b"))  # in no replay
                    await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert len(warnings(caplog)) == 1 and "only with replays" in warnings(caplog)[0]


def test_lost_batches_between_live_ones_are_no_alarm(caplog) -> None:
    async def scenario() -> None:
        async with listening(Timing(quiet=0.05, answer=1, startup=2), buffer=[(0, batch(10, "a"))]) as (
            engine,
            index,
            _,
        ):
            for n in range(1, 17, 2):
                engine.buffer.append((n, batch(10 + n, "a")))
                await until(lambda n=n: index.snapshot("a")["last_seq"] == n)
                engine.buffer.append((n + 1, batch(11 + n, "a")))
                async with asyncio.timeout(3):
                    while index.snapshot("a")["last_seq"] == n:
                        await engine.send(*engine.buffer[-1])
                        await asyncio.sleep(0.005)
            assert index.snapshot("a")["live"] is True

    asyncio.run(scenario())
    assert warnings(caplog) == []


def test_a_connection_that_loses_every_other_batch_is_no_alarm(caplog) -> None:
    """Each one that does arrive shows a gap, and the replay brings both."""

    async def scenario() -> None:
        async with listening(buffer=[(0, batch(10, "a"))]) as (engine, index, _):
            for n in range(1, 17, 2):
                engine.buffer += [(n, batch(10 + n, "a")), (n + 1, batch(11 + n, "a"))]
                await engine.send(*engine.buffer[-1])
                await until(lambda n=n: index.snapshot("a")["last_seq"] == n + 1 and index.snapshot("a")["trusted"])
            assert index.snapshot("a")["live"] is True

    asyncio.run(scenario())
    assert warnings(caplog) == []


def test_an_idle_engine_that_answers_now_and_then_is_no_alarm(caplog) -> None:
    async def scenario() -> None:
        quick = Timing(quiet=0.02, answer=0.05, silence=30, startup=2)
        async with listening(quick, buffer=[(0, batch(10, "a"))]) as (engine, index, _):
            for _ in range(8):
                for engine.answers in (False, True):
                    asked = len(engine.asked)
                    await until(lambda asked=asked: len(engine.asked) >= asked + 2)
            assert index.snapshot("a")["live"] is True

    asyncio.run(scenario())
    assert warnings(caplog) == []


def test_two_addresses_of_different_engines_are_reported(caplog) -> None:
    """The live batches are news to whoever answers the replays. The tree
    follows the one that answers, however many batches the other one sends."""

    async def scenario() -> None:
        async with listening(buffer=[(n, batch(100 + n, "a")) for n in range(50)]) as (engine, index, _):
            for n in range(8):
                engine.buffer.append((50 + n, batch(200 + n, "b")))
                asked = len(engine.asked)
                await engine.send(n, batch(300 + n, "x"))
                await until(lambda asked=asked: len(engine.asked) > asked and index.snapshot("a")["trusted"])
                assert index.snapshot("a")["last_seq"] == 50 + n
            assert blocks(index) == {b"a", b"b"} and index.snapshot("a")["live"] is False

    asyncio.run(scenario())
    assert len(warnings(caplog)) == 1 and "only with replays" in warnings(caplog)[0]


def test_a_worker_is_not_trusted_while_a_gap_is_filled() -> None:
    trusted: list[bool] = []

    async def scenario() -> None:
        def tap(frame: Frame) -> None:
            trusted.append(index.snapshot("a")["trusted"])

        with tempfile.TemporaryDirectory(prefix="kv", dir="/tmp") as directory:
            engine, index = ScriptedEngine(directory), ObservedIndex(["a"], LETTERS)
            engine.buffer = [(0, batch(10, "a"))]
            task = asyncio.create_task(engine.run())
            feed = EventFeed(index, {"a": engine.endpoint}, Timing(quiet=0.05, answer=1, startup=2), tap=tap)
            await feed.start()
            assert index.snapshot("a")["trusted"]
            engine.buffer += [(n, batch(10 + n, "abcd"[n])) for n in (1, 2, 3)]  # none of them is sent live
            await until(lambda: len(trusted) == 4 and index.snapshot("a")["trusted"])
            await feed.aclose()
            task.cancel()
            await asyncio.wait([task])

    asyncio.run(scenario())
    assert trusted == [False] * 4


def test_a_number_missing_inside_a_replay_voids_what_was_known(caplog) -> None:
    """vLLM takes a number before it encodes the batch. If that fails, nobody
    ever gets the batch, and it may have evicted anything."""

    async def scenario() -> None:
        async with listening(buffer=[(n, batch(10 + n, "abcd"[n])) for n in (0, 1, 3)]) as (_, index, _feed):
            assert blocks(index) == {b"d"}
            assert index.snapshot("a")["complete"] is False and index.snapshot("a")["trusted"]

    asyncio.run(scenario())
    assert "index is incomplete" in caplog.text


def test_an_engine_that_does_not_answer_is_reported_once(caplog) -> None:
    caplog.set_level("INFO", logger="gateway.kvevents")

    async def scenario() -> None:
        quick = Timing(quiet=0.05, answer=0.05, silence=0.2, retry=0.05, startup=2)
        async with listening(quick, buffer=[(0, batch(10, "a"))]) as (engine, index, _):
            engine.answers = False
            await until(lambda: "does not replay" in caplog.text)
            await asyncio.sleep(0.3)
            assert not index.snapshot("a")["trusted"]
            engine.answers = True
            await until(lambda: "answers again" in caplog.text)
            assert index.snapshot("a")["trusted"]

    asyncio.run(scenario())
    assert [r.levelname for r in caplog.records if r.name == "gateway.kvevents"] == ["WARNING", "INFO"]


def test_a_batch_it_can_never_read_is_tried_less_and_less_often(caplog) -> None:
    """Each try reads the engine's whole buffer again. Once one succeeds, the
    next failure is a new one."""

    def failures() -> int:
        return sum("listener failed" in r.getMessage() for r in caplog.records)

    async def scenario() -> None:
        buffer = [(0, batch(10, "a")), (1, b"not a batch")]
        patient = Timing(quiet=30, answer=1, retry=0.02, startup=0.1)
        async with listening(patient, buffer=buffer) as (engine, index, _):
            await until(lambda: failures() >= 6)
            engine.buffer.pop()
            await until(lambda: index.snapshot("a")["trusted"])
            await engine.send(1, b"not a batch")
            await until(lambda: failures() >= 7)
            await until(lambda: index.snapshot("a")["trusted"], timeout=0.5)

    asyncio.run(scenario())
    times = [r.created for r in caplog.records if "listener failed" in r.getMessage()]
    assert times[4] - times[3] > 3 * (times[1] - times[0])


def test_a_batch_it_cannot_read_ends_the_trust_and_is_not_quoted(caplog) -> None:
    async def scenario() -> None:
        async with listening(buffer=[(0, batch(10, "a"))]) as (engine, index, _):
            bad = msgspec.msgpack.encode([11, [{"type": "BlockStored", "token_ids": list(b"secret")}], 0])
            engine.buffer.append((1, bad))
            await engine.send(1, bad)
            await until(lambda: sum("listener failed" in r.getMessage() for r in caplog.records) >= 2)
            assert not index.snapshot("a")["trusted"]
            assert index.snapshot("a")["last_seq"] is None, "it holds no batch any more"
            engine.buffer = [(0, batch(10, "a")), (1, batch(11, "b"))]
            await until(lambda: index.snapshot("a")["trusted"])
            assert blocks(index) == {b"a", b"b"}, "it starts again by itself"

    asyncio.run(scenario())
    errors = {str(getattr(r, "fields", {}).get("error")) for r in caplog.records}
    assert "not a batch of vLLM cache events (_Malformed)" in errors
    assert not any("115" in e or "secret" in e for e in errors)


def test_a_long_replay_lets_other_work_run() -> None:
    """Counts batches per step of the task instead of milliseconds."""

    async def scenario() -> None:
        steps = ChunksPerStep()
        buffer = [(n, batch(10 + n, "a")) for n in range(1000)]
        async with listening(buffer=buffer, tap=lambda frame: steps.chunk()) as (_, index, _):
            await until(lambda: index.snapshot("a").get("last_seq") == 999)
        assert steps.longest == 1, "one batch can be a whole long prompt"

    asyncio.run(scenario())


def test_start_does_not_wait_forever_for_an_engine_that_is_not_there() -> None:
    async def scenario() -> None:
        index = ObservedIndex(["a"], LETTERS)
        endpoint = Endpoint("ipc:///tmp/nobody-here.pub", "ipc:///tmp/nobody-here.rep")
        feed = EventFeed(index, {"a": endpoint}, Timing(answer=0.05, startup=0.2))
        async with asyncio.timeout(2):
            await feed.start()
            assert not index.snapshot("a")["trusted"]
            await feed.aclose()
            assert feed._context is not None and feed._context.closed
            assert all(t.done() for t in feed._tasks)

    asyncio.run(scenario())


def test_the_gateway_starts_the_feed_before_serving_and_closes_it() -> None:
    class Feed:
        calls: list[str] = []

        async def start(self) -> None:
            self.calls.append("start")

        async def aclose(self) -> None:
            self.calls.append("aclose")

    app = build_app(Proxy(Config(), StaticPicker(Worker("w", httpx.URL("http://127.0.0.1:1")))), feed=Feed())
    with running(app):
        assert Feed.calls == ["start"]
    assert Feed.calls == ["start", "aclose"]


# --- benchmarks/event_recorder.py, which is this listener with a file


FAST = Timing(quiet=0.2, answer=0.2, retry=0.05, startup=0.2)


def test_batches_lost_before_a_restart_are_not_forgotten(tmp_path, capsys) -> None:
    """The new process is complete, but the recording is not."""

    async def scenario() -> bool:
        with tempfile.TemporaryDirectory(prefix="kv", dir="/tmp") as directory:
            engine = ScriptedEngine(directory)
            engine.buffer = [(3, batch(13, "a"))]
            task, stop = asyncio.create_task(engine.run()), asyncio.Event()
            recording = asyncio.create_task(record({"a": engine.endpoint}, str(tmp_path / "f"), stop, FAST))
            await until(lambda: (tmp_path / "f").exists() and (tmp_path / "f").read_text() != "")
            engine.buffer = [(0, batch(50, "x"))]
            await until(lambda: len((tmp_path / "f").read_text().splitlines()) == 2)
            stop.set()
            complete = await recording
            task.cancel()
            await asyncio.wait([task])
            return complete

    assert not asyncio.run(scenario())
    assert "2 batches, 1 engine restarts, INCOMPLETE: the engine no longer had some batches" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("first", "second", "problem"),
    [
        # The new process no longer has its first batches, and the next number fits.
        ([(0, b"a"), (1, b"b")], [(2, b"x"), (3, b"y")], "no longer had some batches"),
        # One batch cannot be read, and then the engine is replaced.
        ([(0, b"a"), (1, None)], [(0, b"x")], "a batch could not be read"),
    ],
    ids=["numbers-fit", "unreadable"],
)
def test_a_restart_does_not_hide_what_is_missing(tmp_path, capsys, first, second, problem: str) -> None:
    def batches(start: float, given: list[tuple[int, bytes | None]]) -> list[tuple[int, bytes]]:
        return [(n, b"junk" if b is None else batch(start + n, b.decode())) for n, b in given]

    async def scenario() -> bool:
        with tempfile.TemporaryDirectory(prefix="kv", dir="/tmp") as directory:
            engine, out = ScriptedEngine(directory), tmp_path / "f"
            engine.buffer = batches(10, first)
            task, stop = asyncio.create_task(engine.run()), asyncio.Event()
            recording = asyncio.create_task(record({"a": engine.endpoint}, str(out), stop, FAST))
            await until(lambda: out.exists() and len(out.read_text().splitlines()) >= 2)
            engine.buffer = batches(50, second)
            last = second[-1][0]
            await until(lambda: list(read_frames(out))[-1].payload == batch(50 + last, second[-1][1].decode()))
            stop.set()
            complete = await recording
            task.cancel()
            await asyncio.wait([task])
            return complete

    assert not asyncio.run(scenario())
    assert problem in capsys.readouterr().out


def test_a_recording_has_every_batch_once_and_in_order(tmp_path, capsys) -> None:
    async def scenario() -> bool:
        with tempfile.TemporaryDirectory(prefix="kv", dir="/tmp") as directory:
            engine = ScriptedEngine(directory)
            engine.buffer = [(n, batch(10 + n, "a")) for n in range(3)]
            task, stop = asyncio.create_task(engine.run()), asyncio.Event()
            recording = asyncio.create_task(record({"a": engine.endpoint}, str(tmp_path / "f"), stop, FAST))
            await until(lambda: (tmp_path / "f").exists() and len((tmp_path / "f").read_text().splitlines()) == 3)
            engine.buffer += [(n, batch(10 + n, "a")) for n in range(3, 6)]
            await engine.send(*engine.buffer[5])  # 3 and 4 were lost
            await until(lambda: len((tmp_path / "f").read_text().splitlines()) == 6)
            engine.buffer = [(n, batch(90 + n, "a")) for n in range(2)]
            await engine.send(*engine.buffer[1])
            await until(lambda: len((tmp_path / "f").read_text().splitlines()) == 8)
            engine.buffer.append((2, batch(92, "a")))  # not sent live, so only a last check can find it
            stop.set()
            complete = await recording
            task.cancel()
            await asyncio.wait([task])
            return complete

    assert asyncio.run(scenario())
    assert [f.seq for f in read_frames(tmp_path / "f")] == [0, 1, 2, 3, 4, 5, 0, 1, 2]
    assert (tmp_path / "f").stat().st_mode & 0o777 == 0o600, "it contains prompts"
    printed = capsys.readouterr().out.splitlines()
    assert printed == [
        "a: what an engine sent last before it died cannot be checked",
        "a: 9 batches, 1 engine restarts",
    ]


@pytest.mark.parametrize(
    ("first", "answers", "problem"),
    [(4, True, "no longer had some batches"), (0, False, "the last check for missing batches failed")],
)
def test_an_incomplete_recording_says_so(tmp_path, capsys, first: int, answers: bool, problem: str) -> None:
    async def scenario() -> bool:
        with tempfile.TemporaryDirectory(prefix="kv", dir="/tmp") as directory:
            engine = ScriptedEngine(directory)
            engine.buffer, engine.answers = [(first, batch(10, "a"))], answers
            task, stop = asyncio.create_task(engine.run()), asyncio.Event()
            recording = asyncio.create_task(record({"a": engine.endpoint}, str(tmp_path / "f"), stop, FAST))
            await until(lambda: bool(engine.asked))
            await asyncio.sleep(0.05)
            stop.set()
            complete = await asyncio.wait_for(recording, 10)
            task.cancel()
            await asyncio.wait([task])
            return complete

    assert not asyncio.run(scenario())
    out = capsys.readouterr().out
    assert "INCOMPLETE" in out and problem in out
    assert all(json.loads(line)["worker"] == "a" for line in (tmp_path / "f").read_text().splitlines())


def test_a_last_check_without_an_answer_is_no_proof(tmp_path, capsys) -> None:
    """The last batch was lost, and the engine is gone when we ask."""

    async def scenario() -> bool:
        with tempfile.TemporaryDirectory(prefix="kv", dir="/tmp") as directory:
            engine = ScriptedEngine(directory)
            engine.buffer = [(0, batch(10, "a"))]
            task, stop = asyncio.create_task(engine.run()), asyncio.Event()
            recording = asyncio.create_task(record({"a": engine.endpoint}, str(tmp_path / "f"), stop, FAST))
            await until(lambda: (tmp_path / "f").exists() and (tmp_path / "f").read_text() != "")
            engine.answers = False
            stop.set()
            complete = await recording
            task.cancel()
            await asyncio.wait([task])
            return complete

    assert not asyncio.run(scenario())
    assert "INCOMPLETE: the last check for missing batches failed" in capsys.readouterr().out


def test_a_recording_with_late_batches_is_refused(tmp_path, capsys) -> None:
    """All are there, but received_at says when they were replayed. That is
    not forgotten when live ones come again."""

    async def scenario() -> bool:
        with tempfile.TemporaryDirectory(prefix="kv", dir="/tmp") as directory:
            engine, out = ScriptedEngine(directory), tmp_path / "f"
            task, stop = asyncio.create_task(engine.run()), asyncio.Event()
            quick = Timing(quiet=0.03, answer=0.3, startup=0.2)
            recording = asyncio.create_task(record({"a": engine.endpoint}, str(out), stop, quick))
            for n in range(9):
                engine.buffer.append((n, batch(10 + n, "a")))
                await until(lambda n=n: out.exists() and len(out.read_text().splitlines()) == n + 1)
            engine.buffer.append((9, batch(19, "a")))
            async with asyncio.timeout(3):
                while len(out.read_text().splitlines()) == 9:
                    await engine.send(*engine.buffer[-1])
                    await asyncio.sleep(0.005)
            stop.set()
            complete = await recording
            task.cancel()
            await asyncio.wait([task])
            return complete

    assert not asyncio.run(scenario())
    assert "10 batches, 0 engine restarts, LATE" in capsys.readouterr().out


@pytest.mark.parametrize(
    "second", ["a=ipc:///tmp/c,ipc:///tmp/d", "b=ipc:///tmp/a,ipc:///tmp/b"], ids=["id", "address"]
)
def test_the_recorder_takes_each_engine_once(tmp_path, capsys, monkeypatch, second: str) -> None:
    out = tmp_path / "f"
    argv = ["event_recorder", "--worker", "a=ipc:///tmp/a,ipc:///tmp/b", "--worker", second, "--out", str(out)]
    monkeypatch.setattr("sys.argv", argv)

    async def start(*args: object) -> bool:
        return True

    monkeypatch.setattr(event_recorder, "_until_stopped", start)
    with pytest.raises(SystemExit) as e:
        event_recorder.main()
    assert e.value.code == 2 and "twice" in capsys.readouterr().err and not out.exists()
