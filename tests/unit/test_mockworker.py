from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from mockworker import Config, Server
from mockworker.__main__ import main
from mockworker.prefix_cache import PrefixCache
from tests.conftest import wait_for


@pytest.fixture
def mock_url(serve) -> str:
    return serve(Server(Config(ttft=0.001, itl=0.001)), lifespan="off")


def test_stream_format(mock_url: str) -> None:
    body = {"model": "m", "max_tokens": 4, "stream": True, "stream_options": {"include_usage": True}}
    with httpx.Client(trust_env=False) as c, c.stream("POST", mock_url + "/v1/completions", json=body) as r:
        assert r.headers["content-type"] == "text/event-stream"
        events = [line.removeprefix("data: ") for line in r.iter_lines() if line.startswith("data: ")]
    # 4 tokens + 1 usage chunk + [DONE]
    assert len(events) == 6 and events[5] == "[DONE]", events
    assert json.loads(events[4])["usage"] == {
        "prompt_tokens": 0,
        "completion_tokens": 4,
        "total_tokens": 4,
        "prompt_tokens_details": {"cached_tokens": 0},
    }


def test_non_streaming_chat(mock_url: str) -> None:
    r = httpx.post(mock_url + "/v1/chat/completions", json={"max_tokens": 3}, trust_env=False)
    out = r.json()
    assert out["object"] == "chat.completion"
    assert out["choices"][0]["message"]["content"] == " tok0 tok1 tok2"


@pytest.mark.parametrize("body", [b"{", b"[" * 100_000], ids=["cut short", "nested too deeply"])
def test_bad_json(mock_url: str, body: bytes) -> None:
    r = httpx.post(mock_url + "/v1/completions", content=body, trust_env=False)
    assert r.status_code == 400


# --- Prefix cache. A block is 64 "tokens" of 4 bytes.


def prompt(*blocks: str, tail: str = "end") -> bytes:
    """A prompt made of one full block per letter, then a partial block."""
    return ("".join(b * 256 for b in blocks) + tail).encode()


def run(cache: PrefixCache, p: bytes) -> int:
    """One request from start to end. Returns how many blocks it found cached."""
    before = cache.hit_tokens
    held, _ = cache.admit(p)
    cache.free(held)
    return (cache.hit_tokens - before) // 64


def test_cache_hits_are_the_shared_leading_blocks() -> None:
    c = PrefixCache(100)
    assert run(c, prompt("a", "b", "c")) == 0
    assert run(c, prompt("a", "b", "c")) == 3
    assert run(c, prompt("a", "b", "x")) == 2
    assert run(c, prompt("x", "b", "c")) == 0, "a block counts only after the same beginning"
    assert c.queried_tokens == 4 * 193  # 3 blocks and a 3-byte tail, which is one token


def test_cache_always_computes_the_last_token() -> None:
    c = PrefixCache(100)
    p = prompt("a", "b", tail="")  # exactly two blocks
    c.free(c.admit(p)[0])
    assert c.admit(p)[1] == 64


def test_cache_evicts_the_oldest_prompt_from_its_end() -> None:
    c = PrefixCache(4)
    run(c, prompt("a", "b", "c"))
    run(c, prompt("x", "y"))  # 5 blocks: one too many
    assert run(c, prompt("a", "b", "c")) == 2


def test_cache_keeps_the_blocks_of_running_requests() -> None:
    c = PrefixCache(2)
    held, _ = c.admit(prompt("a", "b"))
    run(c, prompt("x", "y"))
    assert run(c, prompt("a", "b")) == 2
    assert c.reset() is False, "blocks are in use"
    c.free(held)
    assert c.reset() is True
    assert run(c, prompt("a", "b")) == 0


def test_a_prefix_is_shared_while_its_first_request_is_still_running() -> None:
    """vLLM registers blocks when it schedules a request, before it computes
    them, so a burst on a new prefix misses once, not once per request."""
    c = PrefixCache(100)
    _, uncached = c.admit(prompt("a", "b"))
    assert uncached == 129
    _, uncached = c.admit(prompt("a", "b"))
    assert uncached == 1
    assert c.hit_tokens == 128


def test_cached_prompt_starts_sooner_and_is_counted(serve) -> None:
    url = serve(Server(Config(ttft=0, itl=0, cache_blocks=100, prefill_per_block=0.1)), lifespan="off")

    def post(path: str, body: dict | None = None) -> httpx.Response:
        return httpx.post(url + path, json=body, trust_env=False)

    def counters() -> dict[str, float]:
        lines = httpx.get(url + "/metrics", trust_env=False).text.splitlines()
        return {ln.split("{")[0]: float(ln.split()[-1]) for ln in lines if ln.startswith("vllm:prefix_cache_")}

    body = {"prompt": prompt("a", "b", "c").decode(), "max_tokens": 1}
    cold = post("/v1/completions", body).elapsed.total_seconds()
    warm = post("/v1/completions", body).elapsed.total_seconds()
    assert cold >= 0.3 and warm < 0.15, (cold, warm)
    assert counters() == {"vllm:prefix_cache_queries_total": 386, "vllm:prefix_cache_hits_total": 192}
    assert post("/reset_prefix_cache").json() == {"success": True}
    post("/v1/completions", body)
    assert counters()["vllm:prefix_cache_hits_total"] == 192


@pytest.mark.parametrize("cache_blocks", [0, 100])
def test_usage_says_how_much_of_the_prompt_was_cached(serve, cache_blocks: int) -> None:
    """In the tokens of the cache, 4 bytes each, as vLLM does with --enable-prompt-tokens-details."""
    url = serve(Server(Config(ttft=0, itl=0, cache_blocks=cache_blocks)))
    body = {"prompt": prompt("a", "b").decode(), "max_tokens": 5}

    def usage(path: str, body: dict) -> dict:
        return httpx.post(url + path, json=body, trust_env=False).json()["usage"]

    cold = {"prompt_tokens": 129, "completion_tokens": 5, "total_tokens": 134}
    assert usage("/v1/completions", body) == {**cold, "prompt_tokens_details": {"cached_tokens": 0}}
    cached = 128 if cache_blocks else 0
    assert usage("/v1/completions", body) == {**cold, "prompt_tokens_details": {"cached_tokens": cached}}
    chat = {"messages": [{"role": "user", "content": "x" * 1000}], "max_tokens": 1}
    assert usage("/v1/chat/completions", chat)["prompt_tokens"] > 250


# --- Slots and vLLM's metrics. A stream's headers arrive before it has a slot,
# so opening streams one after the other fixes their order of arrival.

REAL_SCRAPE = Path(__file__).parents[2] / "experiments/raw/w4-main-principal/vllm-metrics-end-a.txt"
SAMPLE = re.compile(r"([a-zA-Z_:][\w:]*)(?:\{(.+)\})? (\S+)")
LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\["\\n])*)"(?:,|$)')

Samples = dict[str, list[tuple[dict[str, str], float]]]


def parse(text: str) -> tuple[dict[str, str], Samples]:
    """The type of each metric, and the labels and value of each sample by name."""
    types: dict[str, str] = {}
    samples: Samples = {}
    for line in text.splitlines():
        if line.startswith("# TYPE "):
            name, kind = line.split()[2:]
            assert name not in types, f"second TYPE for {name}"
            types[name] = kind
        elif not line.startswith("#"):
            m = SAMPLE.fullmatch(line)
            assert m, line
            name, labels, value = m[1], m[2] or "", m[3]
            assert LABEL.sub("", labels) == "", f"bad labels: {line}"
            family = re.sub("_(bucket|sum|count)$", "", name)
            assert name in types or types.get(family) in ("histogram", "summary"), f"no TYPE before {line}"
            samples.setdefault(name, []).append((dict(LABEL.findall(labels)), float(value)))
    return types, samples


class Stream:
    def __init__(self, response: httpx.Response) -> None:
        self.status, self.read, self.close = response.status_code, response.read, response.close
        self._lines = response.iter_lines()  # kept, because dropping it once it has started closes the stream

    def wait_for_token(self, i: int = 0) -> None:
        while f"tok{i}" not in next(self._lines):
            pass


class Mock:
    """A mockworker, a client for it, and what its /metrics says."""

    def __init__(self, url: str, client: httpx.Client) -> None:
        self.url, self.client = url, client

    def open(self, *, ttft: int = 0, itl: int = 0, tokens: int = 1, fail_after: int = 0, prompt: str = "hi") -> Stream:
        """Starts a stream and returns once its headers are here. Times are in ms."""
        headers = {"X-Mock-TTFT-Ms": str(ttft), "X-Mock-ITL-Ms": str(itl), "X-Mock-Fail-After": str(fail_after)}
        body = {"prompt": prompt, "max_tokens": tokens, "stream": True}
        request = self.client.build_request("POST", self.url + "/v1/completions", json=body, headers=headers)
        return Stream(self.client.send(request, stream=True))

    def metric(self, name: str) -> float:
        """The value of a metric that has one sample."""
        ((_, value),) = parse(self.client.get(self.url + "/metrics").text)[1][name]
        return value

    def load(self) -> tuple[float, float]:
        return self.metric("vllm:num_requests_running"), self.metric("vllm:num_requests_waiting")

    def outcomes(self) -> dict[str, float]:
        samples = parse(self.client.get(self.url + "/metrics").text)[1]["mock_requests_total"]
        return {labels["outcome"]: value for labels, value in samples}

    def recorded(self) -> tuple[float, float, float]:
        """How many queue times, prefill times and inter-token times there are."""
        names = "request_queue_time", "request_prefill_time", "inter_token_latency"
        return tuple(self.metric(f"vllm:{n}_seconds_count") for n in names)


@pytest.fixture
def mock(serve) -> Iterator:
    """mock(max_running=...) starts a mockworker whose tokens take no time by default."""
    with httpx.Client(trust_env=False, timeout=5) as client:
        yield lambda **cfg: Mock(serve(Server(Config(**{"ttft": 0, "itl": 0, **cfg})), lifespan="off"), client)


HOLD = 60_000  # a time to first token, or between tokens, that no test waits for


@pytest.mark.parametrize(("max_running", "load"), [(16, (16, 4)), (0, (20, 0))], ids=["16 slots", "unlimited"])
def test_requests_beyond_the_slots_wait(mock, max_running: int, load: tuple[int, int]) -> None:
    m = mock(max_running=max_running)
    streams = [m.open(ttft=HOLD) for _ in range(20)]
    assert {s.status for s in streams} == {200}, "the status line does not wait for a slot"
    assert m.load() == load
    for s in streams:
        s.close()
    wait_for(lambda: m.load() == (0, 0))


def test_waiting_requests_start_in_arrival_order(mock) -> None:
    m = mock(max_running=1)
    streams = [m.open(tokens=2, itl=HOLD) for _ in range(4)]
    for waiting, s in zip((3, 2, 1, 0), streams, strict=True):
        s.wait_for_token()  # times out if a later request got the slot
        assert m.load() == (1, waiting)
        s.close()


def test_a_client_that_leaves_the_queue_never_starts(mock) -> None:
    m = mock(max_running=1, cache_blocks=100)
    running, leaves, stays = (m.open(ttft=t, prompt=p) for t, p in ((HOLD, "aaaa"), (HOLD, "bbbb" * 10), (0, "cccc")))
    assert m.metric("vllm:prefix_cache_queries_total") == 1, "a prompt counts when it gets a slot, not before"
    leaves.close()
    wait_for(lambda: m.load() == (1, 1))
    assert m.outcomes()["cancelled"] == 1
    running.close()
    stays.read()
    assert m.metric("vllm:prefix_cache_queries_total") == 2, "only the prompts of the other two"
    assert m.outcomes() == {"started": 3, "completed": 1, "cancelled": 2, "failed": 0}


def test_every_ending_gives_its_slot_back(mock) -> None:
    m = mock(max_running=2, cache_blocks=100)
    url = m.url + "/v1/completions"
    for _ in range(5):
        m.open(tokens=3).read()  # finishes
        m.client.post(url, json={"max_tokens": 3})  # finishes, not streamed
        with pytest.raises(httpx.RemoteProtocolError):
            m.open(tokens=3, fail_after=1).read()  # crashes
        decoding = m.open(tokens=2, itl=HOLD)
        decoding.wait_for_token()
        prefilling, waiting, next_in_line = (m.open(ttft=HOLD) for _ in range(3))
        assert m.load() == (2, 2)
        with pytest.raises(httpx.ReadTimeout):  # leaves the queue, not streamed
            m.client.post(url, json={}, timeout=0.05)
        waiting.close()
        # The slot and the client of next_in_line go at about the same time.
        decoding.close()
        next_in_line.close()
        prefilling.close()
        with pytest.raises(httpx.ReadTimeout):  # leaves during its prefill, not streamed
            m.client.post(url, json={}, headers={"X-Mock-TTFT-Ms": str(HOLD)}, timeout=0.2)
    wait_for(lambda: m.load() == (0, 0))
    assert m.outcomes() == {"started": 45, "completed": 10, "cancelled": 30, "failed": 5}
    streams = [m.open(ttft=HOLD) for _ in range(3)]
    assert m.load() == (2, 1), "still two slots, no more and no fewer"
    for s in streams:
        s.close()
    wait_for(lambda: m.load() == (0, 0))
    assert m.client.post(m.url + "/reset_prefix_cache").json() == {"success": True}, "no prompt holds the cache"


def test_what_each_ending_records(mock) -> None:
    m = mock()
    m.open(tokens=4).read()
    assert m.recorded() == (1, 1, 3)
    m.client.post(m.url + "/v1/completions", json={"max_tokens": 4})
    assert m.recorded() == (2, 2, 3), "tokens that are not streamed have no time between them"
    with pytest.raises(httpx.RemoteProtocolError):
        m.open(tokens=4, fail_after=3).read()
    assert m.recorded() == (2, 2, 5), "a crash records only the tokens it sent"

    # vLLM does the same: experiments/raw/week2-drills/vllm-metrics-drill_cancel-{before,after}-a.txt.
    leaves = m.open(tokens=1000, itl=20)
    leaves.wait_for_token(2)
    assert m.recorded()[2] >= 7, "recorded while the stream runs"
    leaves.close()
    wait_for(lambda: m.outcomes()["cancelled"] == 1)
    assert m.recorded()[:2] == (2, 2)
    m.open(ttft=HOLD).close()
    wait_for(lambda: m.outcomes()["cancelled"] == 2)
    assert m.recorded()[:2] == (2, 2)


def test_queue_and_prefill_times_split_at_the_slot(mock) -> None:
    m = mock(max_running=1)
    clients, streams = [], []
    for how in ({"ttft": 300}, {"ttft": 100, "tokens": 4, "itl": 50}):
        clients.append(time.monotonic())
        streams.append(m.open(**how))
    for i, s in enumerate(streams):
        s.read()
        clients[i] = time.monotonic() - clients[i]
    queue, prefill = (m.metric(f"vllm:request_{phase}_time_seconds_sum") for phase in ("queue", "prefill"))
    between = m.metric("vllm:inter_token_latency_seconds_sum")
    assert prefill >= 0.4, "300 ms and 100 ms"
    assert 0.25 <= queue < prefill, "the second request waited for the first one's 300 ms"
    assert between >= 0.15, "3 intervals of 50 ms"
    assert queue + prefill + between <= sum(clients), "the three overlap: some time is counted twice"


def test_metrics_look_like_a_real_vllm_scrape(mock) -> None:
    model = 'a "quoted" \\ path\nin two lines'
    m = mock(model=model)
    m.open(tokens=5).read()
    types, samples = parse(m.client.get(m.url + "/metrics").text)
    real_types, real_samples = parse(REAL_SCRAPE.read_text())

    ours = {name for name in samples if not name.startswith("mock_")}
    assert {"process_start_time_seconds", "vllm:num_requests_waiting", "vllm:request_queue_time_seconds_bucket"} <= ours
    assert {n: t for n, t in types.items() if not n.startswith("mock_")}.items() <= real_types.items()

    def shape(samples: Samples, name: str) -> list[dict[str, str]]:
        """The labels of each sample, in order, without the name of the model."""
        return [{**labels, "model_name": "*"} if "model_name" in labels else labels for labels, _ in samples[name]]

    for name in ours:
        assert shape(samples, name) == shape(real_samples, name), name
        if name.startswith("vllm:"):
            escaped = model.replace("\\", r"\\").replace('"', r"\"").replace("\n", r"\n")
            assert {labels["model_name"] for labels, _ in samples[name]} == {escaped}
    for name, kind in types.items():
        if kind == "histogram":
            buckets = [value for _, value in samples[f"{name}_bucket"]]
            assert buckets == sorted(buckets) and buckets[-1] == samples[f"{name}_count"][0][1] > 0


def test_negative_max_running_is_an_error(monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "argv", ["mockworker", "--max-running", "-1"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "--max-running must not be negative" in capsys.readouterr().err


def test_max_running_reaches_the_server(monkeypatch) -> None:
    """A flag that is accepted and ignored would show 0 waiting forever."""
    servers = []
    monkeypatch.setattr("mockworker.__main__.uvicorn.run", lambda app, **_: servers.append(app))
    monkeypatch.setattr("mockworker.__main__.configure_logging", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["mockworker", "--max-running", "3"])
    main()
    assert servers[0].cfg.max_running == 3
