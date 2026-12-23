"""Sends a workload at its planned times and records what became of each request.

    uv run python -m benchmarks.trace_client --base-url http://127.0.0.1:8080 --model Qwen/Qwen3-8B \
        --workload runs/<run>/workload.jsonl --out runs/<run>/trace.jsonl

`vllm bench serve` reports totals. The index versions are compared request by
request, which needs the prompt tokens vLLM found cached for each one: vLLM
says so in the usage chunk that ends a stream, if it was started with
--enable-prompt-tokens-details. Join the trace to the gateway's "request
finished" lines by request ID to learn when each request was routed.

The load is open loop: a request goes out at its time, however many are still
running. Each has a connection of its own, so none waits for another or is sent
on a connection that the gateway is just closing. The workload is one JSON
object per line, in sending order (benchmarks/trace_workloads.py writes it).

The trace has one line per request, written when the request ends. Times are
Unix seconds, null if the thing did not happen:

    sent_at         the request started to go out on its connection
    first_token_at  the first chunk with a choice, as `vllm bench serve` counts it
    finished_at     the whole response had arrived
    outcome         ok, http_error (any status but 200), truncated (a stream that
                    broke, had an event we cannot read, reported an error or
                    ended without [DONE]) or failed (no response)

Token counts are null when no usage arrived. That is not the same as 0 cached
tokens. Prompts are never printed. Errors go to stderr with the request's ID.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import resource
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, TextIO

import httpx

from benchmarks.week2_evidence import quantile

ENDPOINTS = {"text": ("/v1/completions", "prompt"), "chat": ("/v1/chat/completions", "messages")}
OUTCOMES = ("ok", "http_error", "truncated", "failed")


def read_workload(path: Path) -> list[dict[str, Any]]:
    requests: list[dict[str, Any]] = []
    ids: set[str] = set()
    with path.open() as f:
        for n, line in enumerate(f, 1):
            r = json.loads(line)
            if r["kind"] not in ENDPOINTS or ENDPOINTS[r["kind"]][1] not in r:
                raise ValueError(f"{path}, line {n}: needs kind text with a prompt, or kind chat with messages")
            # The gateway replaces any other ID by its own, and then nothing joins.
            if not re.fullmatch(r"[!-~]{1,128}", r["id"]) or r["id"] in ids:
                raise ValueError(f"{path}, line {n}: the id must be unique, printable ASCII without spaces")
            if r["at"] < (requests[-1]["at"] if requests else 0):
                raise ValueError(f"{path}, line {n}: not in sending order")
            ids.add(r["id"])
            requests.append(r)
    return requests


def encode(request: dict[str, Any], model: str) -> bytes:
    content = ENDPOINTS[request["kind"]][1]
    body = {
        "model": model,
        content: request[content],
        "max_tokens": request["max_tokens"],
        # Always the full length, so paired runs give the engines the same work.
        "ignore_eos": True,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    return json.dumps(body).encode()


async def run(
    requests: list[dict[str, Any]], base_url: str, model: str, out: TextIO, idle_timeout: float = 120.0
) -> list[dict[str, Any]]:
    """Sends every request at its time. Returns their traces in sending order."""
    bodies = [encode(r, model) for r in requests]  # now, not while requests are due
    client = httpx.AsyncClient(
        base_url=base_url,
        timeout=httpx.Timeout(connect=10.0, read=idle_timeout, write=10.0, pool=None),
        limits=httpx.Limits(max_connections=None, max_keepalive_connections=0),
        trust_env=False,
    )
    async with client, asyncio.TaskGroup() as tg:
        # httpx loads its network code on first use, which held up a whole burst
        # by 40 ms. This is not proxied, so no worker and no log sees it.
        with contextlib.suppress(httpx.HTTPError):
            await client.get("/healthz")
        tasks, start = [], time.time()
        for request, body in zip(requests, bodies, strict=True):
            due = start + request["at"]
            await asyncio.sleep(max(0.0, due - time.time()))
            tasks.append(tg.create_task(_send(client, request, body, due, out)))
    return [t.result() for t in tasks]


async def _send(
    client: httpx.AsyncClient, request: dict[str, Any], body: bytes, due: float, out: TextIO
) -> dict[str, Any]:
    trace: dict[str, Any] = {
        "id": request["id"],
        "kind": request["kind"],
        "scheduled_at": due,
        "sent_at": None,
        "first_token_at": None,
        "finished_at": None,
        "status": None,
        "outcome": "failed",
        "worker": None,
        "prompt_tokens": None,
        "cached_tokens": None,
        "completion_tokens": None,
    }

    async def on_event(name: str, info: dict[str, Any]) -> None:
        if name == "http11.send_request_headers.started":
            trace["sent_at"] = time.time()

    try:
        async with client.stream(
            "POST",
            ENDPOINTS[request["kind"]][0],
            content=body,
            headers={"Content-Type": "application/json", "X-Request-ID": request["id"]},
            extensions={"trace": on_event},
        ) as response:
            trace["status"] = response.status_code
            trace["worker"] = response.headers.get("x-worker-id")
            if response.status_code != 200:
                trace["outcome"] = "http_error"
                await response.aread()
                trace["finished_at"] = time.time()
            else:
                trace["outcome"] = "truncated"  # unless it turns out to be complete
                if await _read_stream(response, trace):
                    trace["outcome"], trace["finished_at"] = "ok", time.time()
    except Exception as e:  # whatever it is, it must not end the other requests
        print(f"{request['id']}: {type(e).__name__}", file=sys.stderr)
    out.write(json.dumps(trace) + "\n")
    return trace


async def _read_stream(response: httpx.Response, trace: dict[str, Any]) -> bool:
    """Reads a stream to its end, noting the first token and the usage. True if
    it was complete."""
    done = failed = False
    rest = b""
    # Not aiter_lines(): it also breaks lines at characters like U+2028, which
    # generated text can contain.
    async for data in response.aiter_bytes():
        now = time.time()
        *lines, rest = (rest + data).split(b"\n")
        for line in lines:
            if not line.startswith(b"data:"):
                continue
            event = line.removeprefix(b"data:").strip()
            if event == b"[DONE]":
                done = True
                continue
            chunk = json.loads(event)
            if chunk.get("error"):  # vLLM can fail after it has answered 200
                failed = True
            if chunk.get("choices") and trace["first_token_at"] is None:
                trace["first_token_at"] = now
            if usage := chunk.get("usage"):
                trace["prompt_tokens"] = usage.get("prompt_tokens")
                trace["completion_tokens"] = usage.get("completion_tokens")
                trace["cached_tokens"] = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    return done and not failed


def summary(traces: list[dict[str, Any]]) -> str:
    outcomes = Counter(t["outcome"] for t in traces)
    no_usage = [t for t in traces if t["prompt_tokens"] is None]
    no_cached = sum(t["cached_tokens"] is None for t in traces) - len(no_usage)
    lines = [
        f"{len(traces)} requests: " + ", ".join(f"{outcomes[o]} {o}" for o in OUTCOMES),
        f"without usage: {len(no_usage)} ({sum(t['outcome'] == 'ok' for t in no_usage)} of them ok)",
        f"with usage but no cached tokens: {no_cached}" + (" (--enable-prompt-tokens-details?)" if no_cached else ""),
    ]
    late = [(t["sent_at"] - t["scheduled_at"]) * 1000 for t in traces if t["sent_at"] is not None]
    if late:
        p50, p99 = quantile(late, 0.5), quantile(late, 0.99)
        lines.append(f"send jitter: p50 {p50:.2f} ms, p99 {p99:.2f} ms, max {max(late):.2f} ms ({len(late)} sent)")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", required=True, help="the gateway, e.g. http://127.0.0.1:8080")
    ap.add_argument("--model", required=True, help="model name in every request")
    ap.add_argument("--workload", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True, help="the trace; keep it in runs/")
    # Longer than the gateway's own idle timeout, so that its verdict counts.
    ap.add_argument("--idle-timeout", type=float, default=120.0, help="give up after this many seconds of silence")
    args = ap.parse_args()
    # A connection per running request is an open file each, and macOS starts
    # programs with a limit of 256.
    _, most = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (most, most))
    requests = read_workload(args.workload)
    with args.out.open("w") as out:
        traces = asyncio.run(run(requests, args.base_url, args.model, out, args.idle_timeout))
    print(summary(traces))


if __name__ == "__main__":
    main()
