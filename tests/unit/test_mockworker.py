from __future__ import annotations

import json

import httpx
import pytest

from mockworker import Config, Server
from mockworker.prefix_cache import PrefixCache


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
