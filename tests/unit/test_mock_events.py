"""The mock's cache events, read as a gateway will read them: over real
sockets, into the gateway's own index."""

from __future__ import annotations

import random
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from itertools import islice
from pathlib import Path
from typing import Any

import httpx
import msgspec
import pytest
import zmq

from gateway.kvevents import apply_batch, read_batch
from gateway.kvindex import Prompt
from gateway.observed import ObservedIndex, load_token_bytes
from mockworker import Config, Server
from mockworker.kvevents import Publisher
from mockworker.prefix_cache import PrefixCache
from tests.conftest import running, wait_for

TOKENIZER = Path(__file__).parents[2] / "mockworker" / "tokenizer.json"
BLOCK = 256


def text(*blocks: str, tail: str = "end") -> str:
    """A prompt of one full block per letter, then a partial block."""
    return "".join(b * BLOCK for b in blocks) + tail


# --- The events themselves


def test_each_token_id_is_its_byte() -> None:
    assert load_token_bytes(TOKENIZER) == {n: bytes([n]) for n in range(256)}


# What the ZmqEventPublisher of vLLM 0.34.0 sent, with byte hashes switched on,
# for a batch of its own BlockRemoved, BlockStored (two blocks of two tokens)
# and AllBlocksCleared.
FROM_VLLM = bytes.fromhex(
    "93cb3ff80000000000009384a474797065ac426c6f636b52656d6f766564ac626c6f636b5f68617368657391c410"
    "68686868686868686868686868686868a66d656469756da3475055a967726f75705f69647800de000aa474797065"
    "ab426c6f636b53746f726564ac626c6f636b5f68617368657392c41068686868686868686868686868686868c410"
    "69696969696969696969696969696969b1706172656e745f626c6f636b5f68617368c0a9746f6b656e5f69647394"
    "01020304aa626c6f636b5f73697a6502a76c6f72615f6964c0a66d656469756da3475055a96c6f72615f6e616d65"
    "c0aa65787472615f6b65797392c0c0a967726f75705f6964780081a474797065b0416c6c426c6f636b73436c6561"
    "72656400"
)


def test_events_look_like_vllms() -> None:
    """Same fields in the same order, and the same values where the content does not matter."""
    cache = PrefixCache(2, events=True)
    cache.free(cache.admit(b"x" * BLOCK)[0])
    cache.take_events()
    held, _ = cache.admit(bytes(range(256)) * 2)
    cache.free(held)
    assert cache.reset()
    ours = cache.take_events()

    ts, events, rank = msgspec.msgpack.decode(FROM_VLLM)
    assert (ts, rank) == (1.5, 0)
    # vLLM's cache manager adds the last field to stores, after the class that
    # the payload above was captured from.
    kind = {"BlockStored": ["kv_cache_spec_kind"]}
    assert [list(e) for e in ours] == [list(e) + kind.get(e["type"], []) for e in events]
    content = {"token_ids": list(range(256)) * 2, "block_size": 256, "kv_cache_spec_kind": "full_attention"}
    assert ours[1] == events[1] | content | {"block_hashes": held}
    assert ours[0] == events[0] | {"block_hashes": ours[0]["block_hashes"]}
    assert ours[2] == events[2]


def test_only_new_blocks_are_reported_after_what_they_evict() -> None:
    cache = PrefixCache(3, events=True)
    old = cache.admit(text("a", "b", "c").encode())[0]
    cache.free(old)
    cache.take_events()
    new = cache.admit(text("a", "x", "y").encode())[0]
    c, b, stored = cache.take_events()
    assert (c["block_hashes"], b["block_hashes"]) == ([old[2]], [old[1]])
    assert (stored["parent_block_hash"], stored["block_hashes"]) == (new[0], new[1:])
    assert bytes(stored["token_ids"]) == b"x" * BLOCK + b"y" * BLOCK
    cache.admit(text("a", "x").encode())
    assert cache.take_events() == [], "a prompt that is already cached changes nothing"


def test_a_refused_reset_is_not_reported() -> None:
    cache = PrefixCache(3, events=True)
    cache.admit(text("a").encode())
    cache.take_events()
    assert cache.reset() is False
    assert cache.take_events() == []


def test_reused_blocks_are_reported_again_on_request() -> None:
    """The order is what the KVCacheManager of vLLM 0.34.0 did for the same requests."""
    cache = PrefixCache(4, events=True)

    def request(*blocks: str, tail: str = "end") -> list[dict[str, Any]]:
        cache.free(cache.admit(text(*blocks, tail=tail).encode(), report_reuse=True)[0])
        return cache.take_events()

    request("x")
    [created] = request("a", "b")
    assert created["parent_block_hash"] is None
    assert request("a", "b") == [created], "the same event, though no block was created"
    assert len(cache.keys()) == 3

    reused, removed, stored = request("a", "b", "c", "d")
    assert reused == created
    assert removed["type"] == "BlockRemoved"
    assert stored["parent_block_hash"] == created["block_hashes"][-1]
    [reused] = request("a", "b", tail="")
    assert reused["block_hashes"] == created["block_hashes"][:1], "the last block is computed, not reused"
    assert reused["token_ids"] == created["token_ids"][:BLOCK] and reused["extra_keys"] == [None]


# --- Over sockets


@pytest.fixture
def addresses() -> Iterator[tuple[str, str]]:
    # Not tmp_path: a socket file's path must be shorter than about 100 characters.
    with tempfile.TemporaryDirectory(prefix="kv") as d:
        yield f"ipc://{d}/live", f"ipc://{d}/replay"


def server(addresses: tuple[str, str], cache_blocks: int = 100, buffer: int = 10_000, max_running: int = 0) -> Server:
    live, replay = addresses
    return Server(
        Config(
            ttft=0,
            itl=0,
            max_running=max_running,
            cache_blocks=cache_blocks,
            kv_events=live,
            kv_events_replay=replay,
            kv_events_buffer=buffer,
        )
    )


def complete(url: str, prompt: str, **headers: str) -> dict[str, Any]:
    """One request to its end. Returns its usage."""
    r = httpx.post(
        url + "/v1/completions", json={"prompt": prompt, "max_tokens": 1}, headers=headers, trust_env=False, timeout=10
    )
    assert r.status_code == 200
    return r.json()["usage"]


def post(url: str, path: str, body: Any = None) -> httpx.Response:
    return httpx.post(url + path, json=body, trust_env=False)


class Listener:
    """Subscribes, and rebuilds the worker's cache from what it hears."""

    def __init__(self, addresses: tuple[str, str]) -> None:
        self._context = zmq.Context()
        self._live = self._context.socket(zmq.SUB)
        self._live.subscribe(b"")
        self._live.connect(addresses[0])
        self._replay = self._context.socket(zmq.DEALER)
        self._replay.connect(addresses[1])
        self.index = ObservedIndex(["w"], load_token_bytes(TOKENIZER))
        self.index.trust("w", True)
        self.next = 0  # the number of the batch we need
        self.applied: list[bytes] = []

    def close(self) -> None:
        self._context.destroy(linger=0)

    def join(self, send: Callable[[int], Any]) -> None:
        """Returns when batches arrive live and the index is up to date. Until
        a subscription reaches the publisher, it misses some. send makes the
        publisher send a batch, a new one for each number."""
        for n in range(50):
            send(n)
            if self.heard(0.1) is not None:
                break
        self.catch_up()
        self.follow()

    def heard(self, timeout: float = 2.0) -> tuple[int, bytes] | None:
        """The next live batch, whatever its number. None if there is none in time."""
        if not self._live.poll(timeout * 1000):
            return None
        topic, seq, payload = self._live.recv_multipart()
        assert topic == b""
        return int.from_bytes(seq, "big"), payload

    def replay(self, start: int) -> list[tuple[int, bytes]]:
        self._replay.send_multipart((b"", start.to_bytes(8, "big")))
        batches = []
        while self._replay.poll(2000):
            empty, topic, seq, payload = self._replay.recv_multipart()
            assert (empty, topic) == (b"", b"")
            number = int.from_bytes(seq, "big", signed=True)
            if number == -1:
                assert payload == b""
                return batches
            batches.append((number, payload))
        raise AssertionError("the replay did not end")

    def apply(self, number: int, payload: bytes) -> None:
        if number < self.next:
            return
        assert number == self.next, "a batch is missing"
        apply_batch(self.index, "w", payload)
        self.applied.append(payload)
        self.next += 1

    def catch_up(self) -> None:
        for batch in self.replay(self.next):
            self.apply(*batch)

    def follow(self, quiet: float = 0.2) -> int:
        """Applies live batches until there are none for a while. Returns how many were new."""
        before = self.next
        while (batch := self.heard(quiet)) is not None:
            self.apply(*batch)
        return self.next - before

    def blocks(self) -> set[Any]:
        return set(self.index._workers["w"].blocks)

    def agrees_with(self, cache: PrefixCache) -> bool:
        """With what has arrived so far."""
        self.follow(quiet=0)
        return self.blocks() == cache.keys()

    def kinds(self) -> list[str]:
        """The type of every event applied."""
        return [event["type"] for payload in self.applied for event in msgspec.msgpack.decode(payload)[1]]


@pytest.fixture
def listen(addresses) -> Iterator[Callable[..., Listener]]:
    with ExitStack() as stack:

        def start(url: str | None = None) -> Listener:
            """With the URL of a server, a listener that has joined it."""
            listener = Listener(addresses)
            stack.callback(listener.close)
            if url is not None:
                listener.join(lambda n: complete(url, f"{n:02}" * BLOCK))
            return listener

        yield start


@contextmanager
def held(url: str, prompt: str) -> Iterator[None]:
    """A request that stays in prefill. Leaving cancels it."""
    body, headers = {"prompt": prompt, "max_tokens": 1, "stream": True}, {"X-Mock-TTFT-Ms": "30000"}
    with httpx.Client(trust_env=False, timeout=10) as client:
        with client.stream("POST", url + "/v1/completions", json=body, headers=headers) as r:
            assert r.status_code == 200
            yield


def test_a_late_listener_rebuilds_the_cache(serve, addresses, listen) -> None:
    """Random prompts that share beginnings, in a cache that is too small for them."""
    mock = server(addresses, cache_blocks=24)
    url = serve(mock)
    rng = random.Random(7)

    def prompts(n: int) -> list[str]:
        return [text(*rng.choices("ab", k=rng.randrange(1, 9)), tail=f"question {rng.random()}") for _ in range(n)]

    def at_once(prompts: list[str]) -> None:
        delays = [str(rng.randrange(8)) for _ in prompts]
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(lambda p, d: complete(url, p, **{"X-Mock-TTFT-Ms": d}), prompts, delays))

    at_once(prompts(60))
    late = listen(url)
    assert late.blocks() == mock.cache.keys()

    for prompt in prompts(40):  # one at a time, the index must know what the next request finds
        known = late.index.match("w", Prompt(len(prompt), text=prompt.encode()))
        assert complete(url, prompt)["prompt_tokens_details"] == {"cached_tokens": known // 4}
        wait_for(lambda: late.agrees_with(mock.cache))

    at_once(prompts(60))
    assert late.follow() > 0
    assert late.blocks() == mock.cache.keys()
    assert late.kinds().count("BlockRemoved") > 100
    assert len(late.replay(0)) == late.next


@pytest.mark.parametrize("stream", [True, False])
def test_a_batch_goes_out_when_the_prefill_ends(serve, addresses, listen, stream: bool) -> None:
    mock = server(addresses)
    url = serve(mock)
    listener = listen(url)
    body, headers = {"prompt": text("a"), "max_tokens": 2, "stream": stream}, {"X-Mock-ITL-Ms": "30000"}
    with httpx.Client(trust_env=False, timeout=1) as client, ThreadPoolExecutor(1) as pool:
        run = pool.submit(client.post, url + "/v1/completions", json=body, headers=headers)
        batch = listener.heard(0.7)
        assert batch is not None and mock.stats().cancelled == 0
        listener.apply(*batch)
        with pytest.raises(httpx.ReadTimeout):
            run.result()
    assert listener.blocks() == mock.cache.keys()
    wait_for(lambda: mock.stats().cancelled == 1)
    assert listener.heard(0.3) is None, "its end changed nothing"


def test_a_request_cancelled_in_prefill_reports_what_it_cached(serve, addresses, listen) -> None:
    mock = server(addresses)
    url = serve(mock)
    listener = listen(url)
    with held(url, text("a", "b")):
        assert listener.heard(0.3) is None
        assert len(mock.cache.keys() - listener.blocks()) == 2
    listener.apply(*listener.heard())
    assert listener.blocks() == mock.cache.keys()


def test_a_batch_has_every_change_since_the_last_one(serve, addresses, listen) -> None:
    """vLLM publishes at the end of a step, whichever request made the change."""
    mock = server(addresses)
    url = serve(mock)
    listener = listen(url)
    with held(url, text("a")):
        complete(url, text("b"))
        listener.apply(*listener.heard())
        assert listener.kinds()[-2:] == ["BlockStored", "BlockStored"]
        assert listener.blocks() == mock.cache.keys()
    assert listener.heard(0.3) is None


def test_a_prompt_that_waits_for_a_slot_is_not_cached_yet(serve, addresses, listen) -> None:
    """It is looked up, stored and reported when its request gets the slot, and never if that leaves before."""
    mock = server(addresses, max_running=1)
    url = serve(mock)
    listener = listen(url)
    before, started = mock.cache.keys(), mock.stats().started
    with ThreadPoolExecutor(2) as pool:
        with held(url, text("a")):
            with held(url, text("b")):
                assert listener.heard(0.3) is None
            listener.apply(*listener.heard())
            assert listener.blocks() == mock.cache.keys()
            assert len(mock.cache.keys() - before) == 1, "the block of the request that runs"
            waiting = [pool.submit(complete, url, text("c")) for _ in range(2)]
            wait_for(lambda: mock.stats().started == started + 4)
            assert listener.heard(0.3) is None
        cached = [w.result()["prompt_tokens_details"]["cached_tokens"] for w in waiting]
    assert sorted(cached) == [0, 64], "when the second got the slot, the first had stored the prompt"
    listener.follow()
    assert listener.blocks() == mock.cache.keys()
    assert len(listener.blocks() - before) == 2


def test_what_the_end_of_a_request_evicts_is_reported(serve, addresses, listen) -> None:
    """Two requests that do not fit together: the first to end loses its blocks."""
    mock = server(addresses, cache_blocks=2)
    url = serve(mock)
    listener = listen(url)
    with held(url, text("a", "b")):
        complete(url, text("x", "y"))
        assert listener.follow() == 2
        assert listener.kinds()[-2:] == ["BlockRemoved", "BlockRemoved"]
        assert listener.blocks() == mock.cache.keys()
        assert len(listener.blocks()) == 2


def test_a_reset_is_reported_with_the_next_request(serve, addresses, listen) -> None:
    mock = server(addresses)
    url = serve(mock)
    listener = listen(url)
    before = listener.blocks()
    assert before
    assert post(url, "/reset_prefix_cache").json() == {"success": True}
    assert listener.heard(0.3) is None and listener.replay(listener.next) == []
    complete(url, text("a"))
    listener.apply(*listener.heard())
    assert listener.kinds()[-2:] == ["AllBlocksCleared", "BlockStored"]
    assert listener.blocks() == mock.cache.keys()
    assert not before & listener.blocks()


def test_the_replay_buffer_keeps_the_last_batches(serve, addresses, listen) -> None:
    url = serve(server(addresses, buffer=3))
    listener = listen()
    for letter in "abcde":
        complete(url, text(letter))
    wait_for(lambda: [number for number, _ in listener.replay(0)] == [2, 3, 4])
    assert [number for number, _ in listener.replay(4)] == [4]
    assert listener.replay(5) == []


def test_a_request_can_ask_to_report_what_it_reuses(serve, addresses, listen) -> None:
    url = serve(server(addresses))
    listener = listen(url)
    body = {"prompt": text("a", "b"), "max_tokens": 1}
    for xargs in ({}, None, "full", {"kv_cache_report_mode": "incremental"}, {"kv_cache_report_mode": "full"}):
        assert post(url, "/v1/completions", body | {"vllm_xargs": xargs}).status_code == 200
    (first, created), (second, reused) = listener.heard(), listener.heard()
    assert (first, second) == (listener.next, listener.next + 1), "only the last request reported anything"
    assert msgspec.msgpack.decode(reused)[1] == msgspec.msgpack.decode(created)[1]
    assert listener.heard(0.2) is None


def test_thousands_of_batches_arrive_live_and_in_a_replay(addresses, listen) -> None:
    """More than sockets hold by default. The listener reads neither while they are sent."""
    events = [{"type": "AllBlocksCleared"}]
    with closing(Publisher(*addresses)) as publisher:
        listener = listen()
        listener.join(lambda n: publisher.publish(events))
        listener._replay.send(b"not a replay request")
        for _ in range(5000):
            publisher.publish(events)
        wait_for(lambda: len(listener.replay(listener.next)) == 5000, timeout=10)
        replayed = listener.replay(listener.next)
        assert list(islice(iter(listener.heard, None), len(replayed))) == replayed
    assert [number for number, _ in replayed] == list(range(listener.next, listener.next + 5000))
    ts, *rest = msgspec.msgpack.decode(replayed[-1][1])
    assert 0 <= time.time() - ts < 10 and rest == [events, 0], "the time, the events and vLLM's rank"


def test_closing_sends_what_waits_without_its_delay(addresses, listen) -> None:
    with closing(Publisher(*addresses)) as publisher:
        listener = listen()
        listener.join(lambda n: publisher.publish([]))
        publisher.faults.update({"delay_ms": 4000})
        for _ in range(5):
            # Much more than the sockets take at once, so some is still unsent when the thread ends.
            publisher.publish([{"type": "a later version's event", "filler": "x" * 250_000}])
        start = time.monotonic()
    assert time.monotonic() - start < 2
    assert [listener.heard()[0] - listener.next for _ in range(5)] == [0, 1, 2, 3, 4]


# --- Faults


def test_lost_batches_can_be_replayed(serve, addresses, listen) -> None:
    mock = server(addresses)
    url = serve(mock)
    listener = listen(url)
    n = listener.next
    assert post(url, "/mock/kv-events", {"lose": 2}).json() == {"lose": 2, "repeat": 0, "delay_ms": 0}
    for letter in "abc":
        complete(url, text(letter))
    assert listener.heard()[0] == n + 2
    assert listener.heard(0.2) is None
    listener.catch_up()
    assert listener.next == n + 3 and listener.blocks() == mock.cache.keys()
    assert post(url, "/mock/kv-events", {}).json() == {"lose": 0, "repeat": 0, "delay_ms": 0}


def test_a_repeated_batch_has_the_same_number(serve, addresses, listen) -> None:
    url = serve(server(addresses))
    listener = listen(url)
    n = listener.next
    post(url, "/mock/kv-events", {"repeat": 1, "lose": 1})
    for letter in "abc":
        complete(url, text(letter))
    first, again, other = listener.heard(), listener.heard(), listener.heard()
    assert first == again and first[0] == n + 1 and other[0] == n + 2, "the lost batch comes first"
    assert [number for number, _ in listener.replay(n)] == [n, n + 1, n + 2]


def test_a_delayed_batch_is_late_and_keeps_its_place(serve, addresses, listen) -> None:
    url = serve(server(addresses))
    listener = listen(url)
    n = listener.next
    post(url, "/mock/kv-events", {"delay_ms": 600})
    complete(url, text("a"))
    post(url, "/mock/kv-events", {"delay_ms": 0})
    complete(url, text("b"))
    assert listener.replay(n) == [], "replays are answered, without the late batch"
    assert listener.heard(0.1) is None
    (first, payload), (second, _) = listener.heard(), listener.heard()
    assert (first, second) == (n, n + 1)
    assert 0.6 <= time.time() - read_batch(payload).published_at < 2


@pytest.mark.parametrize(
    "body",
    [
        b"[]",
        b"",
        b"[" * 100_000,
        b'{"drop": 1}',
        b'{"lose": -1}',
        b'{"lose": true}',
        b'{"lose": 1, "delay_ms": 0.5}',
        b'{"lose": 1, "delay_ms": 1000001}',
    ],
    ids=lambda body: body[:40].decode(),
)
def test_unknown_faults_are_refused_and_change_nothing(serve, addresses, body: bytes) -> None:
    url = serve(server(addresses))
    assert httpx.post(url + "/mock/kv-events", content=body, trust_env=False).status_code == 400
    assert post(url, "/mock/kv-events", {}).json() == {"lose": 0, "repeat": 0, "delay_ms": 0}


# --- Starting and stopping


@pytest.mark.parametrize("lifespan", ["on", "off"])
@pytest.mark.parametrize("scheme", ["ipc", "tcp"])
def test_a_new_server_on_the_same_addresses_counts_from_0(addresses, scheme: str, lifespan: str) -> None:
    connect = addresses
    if scheme == "tcp":
        with socket.socket() as a, socket.socket() as b:
            a.bind(("127.0.0.1", 0))
            b.bind(("127.0.0.1", 0))
            ports = a.getsockname()[1], b.getsockname()[1]
        addresses = tuple(f"tcp://*:{port}" for port in ports)
        connect = tuple(f"tcp://127.0.0.1:{port}" for port in ports)
    listener = Listener(connect)
    seen = []
    try:
        for requests in (3, 2):
            mock = server(addresses)
            if lifespan == "off":
                mock.start()
            with running(mock, lifespan=lifespan) as url:
                for n in range(requests):
                    complete(url, text(str(n)))
                wait_for(lambda n=requests: len(listener.replay(0)) == n)
                seen.append(listener.replay(0))
            if lifespan == "off":
                mock.close()
    finally:
        listener.close()
    old, new = seen
    assert [number for number, _ in old] == [0, 1, 2]
    assert [number for number, _ in new] == [0, 1]
    assert read_batch(new[0][1]).published_at > read_batch(old[-1][1]).published_at


def test_a_server_that_was_not_started_says_so(serve, addresses, caplog) -> None:
    url = serve(server(addresses), lifespan="off")
    assert httpx.get(url + "/health", trust_env=False).status_code == 500
    assert "call start() first" in caplog.text


def test_a_closed_server_does_not_run_again(serve, addresses) -> None:
    """Its publisher is gone, so it would answer requests and report nothing."""
    mock = server(addresses)
    mock.start()
    mock.close()
    with pytest.raises(RuntimeError, match="create a new Server"):
        mock.start()
    assert httpx.get(serve(mock, lifespan="off") + "/health", trust_env=False).status_code == 500


def test_a_killed_process_can_be_replaced(addresses) -> None:
    """kill -9 leaves the socket files behind."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    live, replay = addresses
    command = [sys.executable, "-m", "mockworker", "--listen", f"127.0.0.1:{port}", "--ttft", "0ms", "--itl", "0ms"]
    command += ["--cache-blocks", "50", "--kv-events", live, "--kv-events-replay", replay, "--kv-events-buffer", "2"]
    url = f"http://127.0.0.1:{port}"

    def healthy() -> bool:
        try:
            return httpx.get(url + "/health", trust_env=False).status_code == 200
        except httpx.TransportError:
            return False

    listener = Listener(addresses)
    try:
        for requests, kept in ((3, [1, 2]), (1, [0])):
            process = subprocess.Popen(command, cwd=TOKENIZER.parents[1], stderr=subprocess.DEVNULL)
            try:
                wait_for(healthy, timeout=10)
                for n in range(requests):
                    complete(url, text(str(n)))
                wait_for(lambda kept=kept: [number for number, _ in listener.replay(0)] == kept)
            finally:
                process.kill()
                process.wait(timeout=5)
    finally:
        listener.close()


@pytest.mark.parametrize(
    ("flags", "problem"),
    [
        ("--kv-events ipc:///tmp/x", "needs --cache-blocks"),
        ("--cache-blocks 9 --kv-events-replay ipc:///tmp/x", "needs --kv-events"),
        ("--cache-blocks 9 --kv-events ipc:///tmp/x --kv-events-buffer 0", "at least 1"),
        ("--cache-blocks 9 --kv-events tcp://127.0.0.1:5557", "use ipc://PATH or tcp://*:PORT"),
        ("--cache-blocks 9 --kv-events ipc:///no/such/directory/x", "cannot listen on 'ipc:///no/such/directory/x'"),
    ],
)
def test_flags_that_cannot_work_are_refused(monkeypatch, capsys, flags: str, problem: str) -> None:
    from mockworker.__main__ import main

    monkeypatch.setattr(sys, "argv", ["mockworker", *flags.split()])
    with pytest.raises(SystemExit) as e:
        main()
    assert e.value.code == 2 and problem in capsys.readouterr().err


@pytest.mark.parametrize("package", ["zmq", "msgspec"])
def test_a_missing_package_is_explained(monkeypatch, capsys, package: str) -> None:
    from mockworker.__main__ import main

    monkeypatch.delitem(sys.modules, "mockworker.kvevents")
    monkeypatch.setitem(sys.modules, package, None)  # makes its import fail
    monkeypatch.setattr(sys, "argv", ["mockworker", "--cache-blocks", "9", "--kv-events", "ipc:///tmp/x"])
    with pytest.raises(SystemExit) as e:
        main()
    assert e.value.code == 2 and "uv sync --group events" in capsys.readouterr().err


def test_a_mock_without_events_needs_neither_package(serve) -> None:
    code = "import sys, mockworker.__main__ as m; m.Server().start(); print({'zmq', 'msgspec'} & set(sys.modules))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "set()"
    assert post(serve(Server(Config(cache_blocks=1))), "/mock/kv-events", {}).status_code == 404
