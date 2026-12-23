"""Open-loop traffic for the Compose stack: streams that share long prefixes, at
random (Poisson) times, until stopped.

    python deploy/compose/load.py --url http://127.0.0.1:8080 --rate 13

Open loop means a request goes out at its time however many are still running.
A client that waited for answers would slow down with the gateway and hide an
overload. Prints one line of client-side counts every 10 seconds, to compare
with the dashboard. This is demo traffic, not a benchmark: `vllm bench serve`
measures, on the cluster.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import signal
import time
from collections import Counter

import httpx

PREFIX_BYTES, SUFFIX_BYTES = 12288, 768  # Week 4's P2: 3,072 shared tokens and 192 of its own, at 4 bytes per token
OUTPUT_TOKENS = 64


def prompt(prefix: int, request: int) -> str:
    return f"prefix {prefix} ".ljust(PREFIX_BYTES, "p") + f"request {request} ".ljust(SUFFIX_BYTES, "s")


async def one(client: httpx.AsyncClient, url: str, text: str, counts: Counter[str]) -> None:
    body = {"model": "mock", "prompt": text, "max_tokens": OUTPUT_TOKENS, "stream": True}
    start = time.monotonic()
    first, tail, answered = None, b"", False
    try:
        async with client.stream("POST", url + "/v1/completions", json=body) as r:
            answered = True
            async for chunk in r.aiter_raw():
                first = first or time.monotonic()
                tail = (tail + chunk)[-32:]
        if r.status_code != 200:
            counts[f"http_{r.status_code}"] += 1
        elif not tail.endswith(b"data: [DONE]\n\n"):
            counts["cut"] += 1
        else:
            counts["in_time" if first is not None and first - start <= 1.0 else "late"] += 1
    except httpx.HTTPError as e:
        # Cut if the status line had arrived, whether or not a token had. Before that, the gateway is unreachable.
        counts["cut" if answered else f"failed_{type(e).__name__}"] += 1


async def report(counts: Counter[str], running: set[asyncio.Task[None]]) -> None:
    while True:
        await asyncio.sleep(10)
        print(json.dumps({"unix_time": round(time.time()), "running": len(running), **counts}), flush=True)


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", required=True, help="gateway base URL")
    ap.add_argument("--rate", type=float, default=13.0, help="requests per second, on average")
    ap.add_argument("--prefixes", type=int, default=80, help="how many different prefixes the prompts share")
    ap.add_argument("--requests", type=int, help="stop after this many (default: run until stopped)")
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()
    if args.rate <= 0 or args.prefixes < 1:
        ap.error("--rate must be positive and --prefixes at least 1")

    rng = random.Random(args.seed)
    counts: Counter[str] = Counter()
    running: set[asyncio.Task[None]] = set()
    stop = asyncio.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(s, stop.set)
    timeout = httpx.Timeout(connect=5, read=120, write=10, pool=5)
    limits = httpx.Limits(max_connections=None, max_keepalive_connections=100)
    async with httpx.AsyncClient(timeout=timeout, limits=limits, trust_env=False) as client:
        reporter = asyncio.create_task(report(counts, running))
        n, due = 0, time.monotonic()
        while args.requests is None or n < args.requests:
            due += rng.expovariate(args.rate)
            try:  # sleep until the next request is due, or stop
                await asyncio.wait_for(stop.wait(), max(0.0, due - time.monotonic()))
                break
            except TimeoutError:
                pass
            task = asyncio.create_task(one(client, args.url, prompt(rng.randrange(args.prefixes), n), counts))
            running.add(task)
            task.add_done_callback(running.discard)
            n += 1
        if running and not stop.is_set():
            await asyncio.wait(running)
        reporter.cancel()
        for task in running:
            task.cancel()
    print(json.dumps({"sent": n, **counts}), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
