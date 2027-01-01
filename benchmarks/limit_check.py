"""Proves on running engines that the gateway's limit holds.

    python -m benchmarks.limit_check --gateway http://127.0.0.1:20010 --limit 18 --model M --out limit-check.json

Sends more streams at once than the workers may hold together, and reads each
engine's own running and waiting gauges every 50 ms while they run. Fails unless
every request got a 200 or a 429, as many as fit were accepted, the limit was
reached, and no engine ever had more requests than the limit.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path

import httpx

from benchmarks.route_sampler import parse_metrics


async def check(gateway: str, limit: int, model: str, requests: int, tokens: int) -> tuple[dict, list[str]]:
    limits = httpx.Limits(max_connections=None)
    async with httpx.AsyncClient(timeout=60, limits=limits, trust_env=False) as client:

        async def debug() -> dict:
            return (await client.get(gateway + "/debug/workers")).raise_for_status().json()

        before = await debug()
        urls = {w["id"]: w["url"].rstrip("/") for w in before["workers"] if w["health"] == "up"}
        engine_peak, gateway_peak = Counter(dict.fromkeys(urls, 0)), Counter(dict.fromkeys(urls, 0))

        async def watch() -> None:
            while True:
                for w in (await debug())["workers"]:
                    if w["id"] in urls:
                        gateway_peak[w["id"]] = max(gateway_peak[w["id"]], w["in_flight"])
                for i, url in urls.items():
                    gauges = parse_metrics((await client.get(url + "/metrics")).text)
                    held = int((gauges["running"] or 0) + (gauges["waiting"] or 0))
                    engine_peak[i] = max(engine_peak[i], held)
                await asyncio.sleep(0.05)

        async def send(n: int) -> int:
            body = {"model": model, "prompt": f"Request {n}: count up from {n}.", "max_tokens": tokens,
                    "ignore_eos": True, "stream": True}  # fmt: skip
            async with client.stream("POST", gateway + "/v1/completions", json=body) as r:
                text = (await r.aread()).decode()
            if r.status_code == 200 and "data: [DONE]" not in text:
                return 0  # cut
            return r.status_code

        watcher = asyncio.create_task(watch())
        statuses = Counter(await asyncio.gather(*(send(n) for n in range(requests))))
        watcher.cancel()
        await asyncio.wait([watcher])
        if not watcher.cancelled() and (error := watcher.exception()):
            raise error
        after = await debug()

    room = limit * len(urls)
    result = {
        "limit": limit,
        "requests": requests,
        "accepted": statuses[200],
        "rejected": statuses[429],
        "peak_running_plus_waiting": dict(engine_peak),
        "peak_in_flight": dict(gateway_peak),
    }
    problems = []
    if before.get("admission", {}).get("max_in_flight") != limit:
        problems.append(f"the gateway's limit is not {limit}: {before.get('admission')}")
    if other := {s: n for s, n in statuses.items() if s not in (200, 429)}:
        problems.append(f"answers other than 200 and 429 (0 = cut): {other}")
    if statuses[200] < min(room, requests):
        problems.append(f"only {statuses[200]} accepted, although {room} fit")
    if requests > room and not statuses[429]:
        problems.append("nothing was rejected")
    if over := {i: n for i, n in (engine_peak | gateway_peak).items() if n > limit}:
        problems.append(f"over the limit: {over}")
    if requests > room and (short := {i: n for i, n in gateway_peak.items() if n < limit}):
        problems.append(f"the limit was never reached, so this proves nothing: {short}")
    if left := {w["id"]: w["in_flight"] for w in after["workers"] if w["in_flight"]}:
        problems.append(f"still in flight at the end: {left}")
    return result, problems


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--gateway", required=True)
    ap.add_argument("--limit", required=True, type=int)
    ap.add_argument("--model", required=True)
    ap.add_argument("--requests", type=int, default=40)
    ap.add_argument("--tokens", type=int, default=128, help="per request: long enough that all of them overlap")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    result, problems = asyncio.run(
        check(args.gateway.rstrip("/"), args.limit, args.model, args.requests, args.tokens)
    )
    print(json.dumps(result))
    if args.out:
        args.out.write_text(json.dumps(result, indent=2) + "\n")
    if problems:
        sys.exit("limit check failed: " + "; ".join(problems))


if __name__ == "__main__":
    main()
