from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import resource
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from benchmarks.trace_client import main, read_workload, run, summary
from gateway.app import build_app
from gateway.proxy import Config, Proxy, StaticPicker, Worker
from tests.conftest import wait_for

SECRET = "a private prompt"
USAGE = {"prompt_tokens": 100, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 64}}
UNREADABLE = {"not-an-object": b"[1]", "not-utf-8": b'{"choices": [{"text": "\xff"}]}'}


@pytest.fixture(autouse=True)
def file_limit() -> Iterator[None]:
    """Every test starts with macOS's limit on open files, or this machine's if
    that is lower. main() raises it for the process, so it is put back."""
    before = resource.getrlimit(resource.RLIMIT_NOFILE)
    low = 256 if before[1] == resource.RLIM_INFINITY else min(256, before[1])
    resource.setrlimit(resource.RLIMIT_NOFILE, (low, before[1]))
    yield
    resource.setrlimit(resource.RLIMIT_NOFILE, before)


def request(id: str, at: float = 0.0, chat: bool = False) -> dict[str, Any]:
    content = {"messages": [{"role": "user", "content": SECRET}]} if chat else {"prompt": SECRET}
    return {"id": id, "at": at, "kind": "chat" if chat else "text", "group": "p0", "max_tokens": 2, **content}


def save(path: Path, requests: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in requests))
    return path


def run_main(tmp_path: Path, monkeypatch, base_url: str, requests: list[dict[str, Any]], idle: float) -> list[dict]:
    """Runs the command. Returns the lines of its trace, in the order they were written."""
    workload, out = save(tmp_path / "workload.jsonl", requests), tmp_path / "trace.jsonl"
    args = ["trace_client", "--base-url", base_url, "--model", "m", "--workload", str(workload), "--out", str(out)]
    monkeypatch.setattr("sys.argv", [*args, "--idle-timeout", str(idle)])
    main()
    return [json.loads(line) for line in out.read_text().splitlines()]


async def not_a_completion(scope, send) -> bool:
    """The client opens with a GET /healthz, which a gateway answers itself."""
    if scope["path"].startswith("/v1/"):
        return False
    await send({"type": "http.response.start", "status": 404, "headers": []})
    await send({"type": "http.response.body", "body": b""})
    return True


class Upstream:
    """Streams like vLLM. What goes wrong is in the request's ID."""

    def __init__(self) -> None:
        self.bodies: dict[str, tuple[str, dict[str, Any]]] = {}

    async def __call__(self, scope, receive, send) -> None:
        if await not_a_completion(scope, send):
            return
        id = dict(scope["headers"])[b"x-request-id"].decode()
        body = b""
        while (message := await receive())["type"] == "http.request":
            body += message["body"]
            if not message["more_body"]:
                break
        self.bodies[id] = (scope["path"], json.loads(body))

        async def event(data: Any, more: bool = True) -> None:
            raw = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
            raw = b"data: " + raw + b"\n\n"
            # In two pieces, the first ending in the middle of a line.
            await send({"type": "http.response.body", "body": raw[:9], "more_body": True})
            await asyncio.sleep(0.001)
            await send({"type": "http.response.body", "body": raw[9:], "more_body": more})

        status = 500 if id == "error-500" else 200
        await send({"type": "http.response.start", "status": status, "headers": []})
        if status == 500:
            await send({"type": "http.response.body", "body": b'{"error": "broken"}'})
            return
        await asyncio.sleep(0.02)
        if id != "no-choice":
            await event({"choices": [{"text": "one\u2028line \u0085"}]})  # JSON leaves both of these as they are
        if id == "crash":
            return  # without the end of the body: uvicorn drops the connection
        if id == "silent":  # longer than the client waits, but not than httpx's default of 5 seconds
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(receive(), 3)  # returns when the client leaves
        if id in UNREADABLE:
            await event(UNREADABLE[id])
        if id != "no-choice":
            await event({"choices": [{"text": "two"}]})
        if id == "error-event":
            await event({"error": {"message": "engine died"}})
        elif id == "no-cached-count":
            await event({"choices": [], "usage": {**USAGE, "prompt_tokens_details": None}})
        elif id == "nothing-cached":
            await event({"choices": [], "usage": {**USAGE, "prompt_tokens_details": {"cached_tokens": 0}}})
        elif id != "no-usage":
            await event({"choices": [], "usage": USAGE})
        if id == "no-done":
            await send({"type": "http.response.body", "body": b""})
        else:
            await event(b"[DONE]", more=False)


def test_every_way_a_request_can_end(serve, tmp_path, monkeypatch, capsys, caplog) -> None:
    """Through a real gateway, whose log must tell the same story."""
    caplog.set_level(logging.INFO, logger="gateway.proxy")
    upstream = Upstream()
    worker = Worker("w0", httpx.URL(serve(upstream, lifespan="off")))
    gateway = serve(build_app(Proxy(Config(), StaticPicker(worker))))
    ends = {
        "ok": ("ok", 200, (100, 64, 2)),
        "nothing-cached": ("ok", 200, (100, 0, 2)),
        "silent": ("truncated", 200, (None, None, None)),
        "not-an-object": ("truncated", 200, (None, None, None)),
        "not-utf-8": ("truncated", 200, (None, None, None)),
        "no-choice": ("ok", 200, (100, 64, 2)),
        "no-cached-count": ("ok", 200, (100, None, 2)),
        "no-usage": ("ok", 200, (None, None, None)),
        "error-500": ("http_error", 500, (None, None, None)),
        "crash": ("truncated", 200, (None, None, None)),
        "error-event": ("truncated", 200, (None, None, None)),
        "no-done": ("truncated", 200, (100, 64, 2)),
    }
    requests = [request(id, n * 0.01, chat=n % 2 == 1) for n, id in enumerate(ends)]
    traces = {t["id"]: t for t in run_main(tmp_path, monkeypatch, gateway, requests, idle=1)}
    assert {
        id: (t["outcome"], t["status"], (t["prompt_tokens"], t["cached_tokens"], t["completion_tokens"]))
        for id, t in traces.items()
    } == ends
    wait_for(lambda: sum(r.getMessage() == "request finished" for r in caplog.records) == len(ends))
    log = {r.fields["request_id"]: r.fields for r in caplog.records if r.getMessage() == "request finished"}
    for id, t in traces.items():
        assert t["worker"] == log[id]["worker"] == "w0"
        assert t["scheduled_at"] <= t["sent_at"] + 0.001
        assert t["sent_at"] <= log[id]["routed_at"] <= log[id]["released_at"]
        assert (t["finished_at"] is not None) == (t["outcome"] in ("ok", "http_error"))
        assert (t["first_token_at"] is None) == (id in ("error-500", "no-choice"))
        if t["first_token_at"] is not None:
            assert log[id]["routed_at"] <= t["first_token_at"] < (t["finished_at"] or float("inf"))
        if t["outcome"] == "ok":
            assert log[id]["released_at"] <= t["finished_at"], "the slot is free before the client knows it is done"

    path, body = upstream.bodies["ok"]
    assert path == "/v1/completions" and body["prompt"] == SECRET
    assert (body["model"], body["max_tokens"], body["stream"]) == ("m", 2, True)
    assert body["stream_options"] == {"include_usage": True}
    assert (body["ignore_eos"], body["temperature"]) == (True, 0), "paired runs get the same work"
    path, body = upstream.bodies["nothing-cached"]
    assert path == "/v1/chat/completions" and body["messages"] == [{"role": "user", "content": SECRET}]

    printed = capsys.readouterr()
    assert "12 requests: 5 ok, 1 http_error, 6 truncated, 0 failed" in printed.out
    assert "without usage: 7 (1 of them ok)" in printed.out
    assert "with usage but no cached tokens: 1" in printed.out
    assert "(12 sent)" in printed.out
    assert set(printed.err.splitlines()) == {
        "crash: RemoteProtocolError",
        "silent: ReadTimeout",
        "not-an-object: AttributeError",
        "not-utf-8: UnicodeDecodeError",
    }
    assert SECRET not in printed.out + printed.err + str(traces) + caplog.text


def test_a_request_without_a_worker_has_no_routing_times_in_the_log(serve, caplog) -> None:
    class Nobody(StaticPicker):
        def pick(self, scope, body, exclude=()):
            return None

    caplog.set_level(logging.INFO, logger="gateway.proxy")
    gateway = serve(build_app(Proxy(Config(), Nobody(Worker("w0", httpx.URL("http://127.0.0.1:1"))))))
    [trace] = asyncio.run(run([request("r")], gateway, "m", io.StringIO()))
    assert (trace["outcome"], trace["status"], trace["worker"]) == ("http_error", 503, None)
    wait_for(lambda: any(r.getMessage() == "request finished" for r in caplog.records))
    [log] = [r.fields for r in caplog.records if r.getMessage() == "request finished"]
    assert not {"worker", "routed_at", "released_at"} & set(log)


def test_a_gateway_that_does_not_answer(capsys) -> None:
    out = io.StringIO()
    [trace] = asyncio.run(run([request("r")], "http://127.0.0.1:1", "m", out))
    assert trace == json.loads(out.getvalue())
    assert trace["outcome"] == "failed" and trace["scheduled_at"] > 0
    unset = ("sent_at", "first_token_at", "finished_at", "status", "worker", "prompt_tokens", "cached_tokens")
    assert [trace[k] for k in unset] == [None] * len(unset)
    assert capsys.readouterr().err == "r: ConnectError\n"
    assert "1 failed" in summary([trace]) and "jitter" not in summary([trace])


def test_a_proxy_in_the_environment_is_not_used(serve, monkeypatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    base = serve(Upstream(), lifespan="off")
    traces = asyncio.run(run([request("ok"), request("error-500")], base, "m", io.StringIO()))
    # In sending order, although the second one ends first.
    assert [(t["id"], t["outcome"]) for t in traces] == [("ok", "ok"), ("error-500", "http_error")]


def test_requests_go_out_on_time_whatever_the_others_do(serve, tmp_path, monkeypatch) -> None:
    """More requests than httpx opens connections for by default. Both ends of
    them are in this process, so they are also more files than it may open when
    the client starts. None gets an answer until the last one has arrived."""
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    if hard != resource.RLIM_INFINITY and hard < 400:
        pytest.skip(f"needs about 300 open files, and this machine allows {hard}")
    n, arrived, everyone = 130, 0, None

    async def upstream(scope, receive, send) -> None:
        nonlocal arrived, everyone
        if await not_a_completion(scope, send):
            return
        everyone = everyone or asyncio.Event()
        arrived += 1
        if arrived == n:
            everyone.set()
        await everyone.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"data: [DONE]\n\n"})

    base = serve(upstream, lifespan="off")
    requests = [request(f"r{i:03d}", at=i * 0.002) for i in range(n)]
    traces = sorted(run_main(tmp_path, monkeypatch, base, requests, idle=10), key=lambda t: t["id"])
    assert [t["id"] for t in traces] == [r["id"] for r in requests]
    assert {t["outcome"] for t in traces} == {"ok"}
    planned = [t["scheduled_at"] - traces[0]["scheduled_at"] for t in traces]
    assert planned == pytest.approx([r["at"] for r in requests], abs=1e-5)
    # Never early. How late depends on the machine: the client's summary says.
    assert all(t["sent_at"] - t["scheduled_at"] > -0.001 for t in traces)


def test_summary_counts_and_send_jitter() -> None:
    trace = {"scheduled_at": 1000.0, "outcome": "ok", "prompt_tokens": 9, "cached_tokens": 0}
    traces = [{**trace, "sent_at": 1000 + ms / 1000} for ms in range(1, 101)]
    traces += [{**trace, "sent_at": None, "outcome": "failed", "prompt_tokens": None, "cached_tokens": None}]
    assert summary(traces).splitlines() == [
        "101 requests: 100 ok, 0 http_error, 0 truncated, 1 failed",
        "without usage: 1 (0 of them ok)",
        "with usage but no cached tokens: 0",
        "send jitter: p50 50.00 ms, p99 99.00 ms, max 100.00 ms (100 sent)",
    ]


@pytest.mark.parametrize(
    ("requests", "problem"),
    [
        ([request("a", 1), request("b", 0.5)], "line 2: not in sending order"),
        ([request("a", -1)], "line 1: not in sending order"),
        ([request("a"), request("a")], "line 2: the id must be unique"),
        ([request("two words")], "line 1: the id"),
        ([request("a") | {"kind": "image"}], "line 1: needs kind"),
        ([request("a") | {"kind": "chat"}], "line 1: needs kind"),
    ],
)
def test_a_workload_that_cannot_be_sent_as_planned_is_refused(tmp_path, requests, problem: str) -> None:
    with pytest.raises(ValueError, match=problem) as e:
        read_workload(save(tmp_path / "w.jsonl", requests))
    assert SECRET not in str(e.value)
