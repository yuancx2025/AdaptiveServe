from __future__ import annotations

import json

import httpx
import pytest

from mockworker import Config, Server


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
    assert json.loads(events[4])["usage"]["completion_tokens"] == 4


def test_non_streaming_chat(mock_url: str) -> None:
    r = httpx.post(mock_url + "/v1/chat/completions", json={"max_tokens": 3}, trust_env=False)
    out = r.json()
    assert out["object"] == "chat.completion"
    assert out["choices"][0]["message"]["content"] == " tok0 tok1 tok2"


def test_bad_json(mock_url: str) -> None:
    r = httpx.post(mock_url + "/v1/completions", content=b"{", trust_env=False)
    assert r.status_code == 400
