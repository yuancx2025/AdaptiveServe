"""Deterministic, open-loop P5 replay and 1:1 route log join.

Prepare writes private synthetic prompts; only client timing/allowlisted joined
CSV and non-prompt metadata should be exported. A failure invalidates a cell.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import time
from pathlib import Path

import httpx

from benchmarks.prefix_workload import prompts
from benchmarks.week4_report import read_csv, write_csv
from benchmarks.week4_screen import trace


def prepare(args):
    from transformers import AutoTokenizer

    tok = AutoTokenizer.from_pretrained(args.tokenizer, revision=args.revision, local_files_only=True)
    jobs, activations, schedule = trace(args.candidate, args.rate, args.seed, args.measured)
    texts = prompts(tok, [j.prefix for j in jobs], 3072, 192, args.seed)
    for text in texts:
        if len(tok.encode(text, add_special_tokens=False)) != 3264:
            raise ValueError("tokenizer length mismatch")
    # Verify real rendered shared prefixes via token boundaries, not just sizes.
    actual = {}
    for j, text in zip(jobs, texts, strict=True):
        tokens = tok.encode(text, add_special_tokens=False)
        shared = tuple(tokens[:3072])
        if j.prefix in actual and actual[j.prefix] != shared:
            raise ValueError("prefix changed across same synthetic prefix")
        actual[j.prefix] = shared
    if len(set(actual.values())) != len(actual):
        raise ValueError("duplicate shared prefix")
    bpt = sum(len(t.encode()) for t in texts) / (len(texts) * 3264)
    with args.output.open("w") as f:
        for j, t in zip(jobs, texts, strict=True):
            # Private, gitignored source trace. Never use this as published evidence.
            f.write(
                json.dumps(
                    {
                        "ordinal": j.ordinal,
                        "at_ms": j.at_ms,
                        "cohort": "measured" if j.measured else "prelude",
                        "episode": j.episode,
                        "rank": j.rank,
                        "epoch": j.epoch,
                        "requested": j.output,
                        "prompt": t,
                    },
                    separators=(",", ":"),
                )
                + "\n"
            )
    args.metadata.write_text(
        json.dumps(
            {
                "candidate": args.candidate,
                "rate": args.rate,
                "seed": args.seed,
                "measured": args.measured,
                "prelude": len(jobs) - args.measured,
                "bytes_per_token": bpt,
                "input_tokens": 3264,
                "activations": len(activations),
                "epochs": len(schedule),
                "ignore_eos": True,
            },
            indent=2,
        )
        + "\n"
    )


async def request(client, base, item, body, start, request_id):
    sent = time.perf_counter()
    result = {
        "request_id": request_id,
        **{k: item[k] for k in ("ordinal", "at_ms", "cohort", "episode", "rank", "epoch", "requested")},
        "actual_ms": (sent - start) * 1000,
        "ttft_ms": None,
        "latency_ms": None,
        "tpot_ms": None,
        "realized": None,
        "input_tokens": None,
        "worker": "",
        "outcome": "invalid",
        "http_status": None,
    }
    first = None
    done = False
    try:
        async with client.stream(
            "POST",
            base + "/v1/completions",
            content=body,
            headers={"content-type": "application/json", "X-Request-ID": request_id},
        ) as resp:
            result["http_status"] = resp.status_code
            result["worker"] = resp.headers.get("x-worker-id", "")
            if resp.headers.get("x-request-id") != request_id:
                raise ValueError("request ID mismatch")
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data = line[6:]
                if done:
                    raise ValueError("unexpected data after DONE")
                if data == "[DONE]":
                    done = True
                    continue
                payload = json.loads(data)
                if payload.get("choices") and first is None:
                    # Match vLLM bench completion stream semantics: first
                    # completion event, not headers or usage-only chunks.
                    first = time.perf_counter()
                if (usage := payload.get("usage")) is not None:
                    result["realized"] = usage.get("completion_tokens")
                    result["input_tokens"] = usage.get("prompt_tokens")
        elapsed = (time.perf_counter() - sent) * 1000
        result["latency_ms"] = elapsed
        if first is None or not done or result["realized"] != item["requested"]:
            raise ValueError("missing token timing, terminator or output length")
        result["ttft_ms"] = (first - sent) * 1000
        result["tpot_ms"] = (elapsed - result["ttft_ms"]) / (item["requested"] - 1) if item["requested"] > 1 else 0
        result["outcome"] = "ok"
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
        result["outcome"] = type(exc).__name__
        result["latency_ms"] = (time.perf_counter() - sent) * 1000
    return result


async def replay(items, base, model, cell, *, transport=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", cell):
        raise ValueError("invalid cell ID")
    offsets = [x["at_ms"] for x in items]
    if not offsets or any(not math.isfinite(v) or v < 0 for v in offsets) or offsets != sorted(offsets):
        raise ValueError("invalid scheduled arrival order")
    if [x["ordinal"] for x in items] != list(range(len(items))):
        raise ValueError("unexpected ordinals")
    encoded = [
        json.dumps(
            {
                "model": model,
                "prompt": x["prompt"],
                "max_tokens": x["requested"],
                "ignore_eos": True,
                "temperature": 0,
                "stream": True,
                "stream_options": {"include_usage": True},
            },
            separators=(",", ":"),
        ).encode()
        for x in items
    ]
    timeout = httpx.Timeout(connect=10, read=120, write=30, pool=30)
    async with httpx.AsyncClient(
        timeout=timeout,
        limits=httpx.Limits(max_connections=None, max_keepalive_connections=256),
        trust_env=False,
        transport=transport,
    ) as client:
        start = time.perf_counter()
        wall_start = time.time()
        tasks = []
        try:
            for item, body in zip(items, encoded, strict=True):
                await asyncio.sleep(max(0, start + item["at_ms"] / 1000 - time.perf_counter()))
                tasks.append(
                    asyncio.create_task(request(client, base, item, body, start, f"{cell}-{item['ordinal']:05d}"))
                )
            # Bound drain (not submission concurrency); cancel all tasks on exit.
            rows = await asyncio.wait_for(asyncio.gather(*tasks), timeout=180)
            return [{**row, "anchor_unix": wall_start} for row in rows]
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def joined(client_rows, logs, *, require_input=True):
    """Never export raw log lines, arbitrary request content or raw hosts."""
    expected = {r["request_id"]: r for r in client_rows}
    if len(expected) != len(client_rows):
        raise ValueError("duplicate client ID")
    found = {}
    for log in logs:
        if log.get("msg") != "request finished":
            continue
        rid = log.get("request_id")
        if rid not in expected or rid in found:
            raise ValueError("unexpected or duplicate gateway request ID")
        found[rid] = log
    if set(found) != set(expected):
        raise ValueError("missing route evidence")
    rows = []
    for rid, c in expected.items():
        log = found[rid]
        evidence = log.get("route_evidence")
        if (
            c["outcome"] != "ok"
            or log["outcome"] != "ok"
            or log["truncated"]
            or c["worker"] != log["worker"]
            or (require_input and int(c["input_tokens"]) != 3264)
            or int(c["realized"]) != int(c["requested"])
        ):
            raise ValueError(f"invalid result for {rid}")
        if not evidence or len(evidence["candidates"]) != 2:
            raise ValueError("missing two-candidate diagnostic")
        by_id = {x["worker"]: x for x in evidence["candidates"]}
        if set(by_id) != {"replica-a", "replica-b"}:
            raise ValueError("unexpected worker IDs")
        chosen = by_id[c["worker"]]
        affinity = by_id[evidence["affinity_only"]]
        am, cm = affinity["matched_bytes"], chosen["matched_bytes"]
        opportunity = am >= 1024 and any(x["matched_bytes"] < am for x in by_id.values())
        conflict = opportunity and any(
            x["matched_bytes"] < am and x["queue"] < affinity["queue"] for x in by_id.values()
        )
        # Only the reviewed client/route fields (worker IDs are synthetic).
        rows.append(
            {
                **{
                    k: c[k]
                    for k in (
                        "request_id",
                        "ordinal",
                        "at_ms",
                        "cohort",
                        "episode",
                        "rank",
                        "epoch",
                        "requested",
                        "actual_ms",
                        "ttft_ms",
                        "latency_ms",
                        "tpot_ms",
                        "realized",
                        "input_tokens",
                        "worker",
                        "outcome",
                        "http_status",
                    )
                },
                "policy": log["policy"],
                "routing_duration_ms": log["routing_duration_ms"],
                "affinity_only": evidence["affinity_only"],
                "gap8": evidence["gap8"],
                "least_request": evidence["least_request"],
                "chosen_match": cm,
                "affinity_match": am,
                "opportunity": int(opportunity),
                "conflict": int(conflict),
                "diversion": int(opportunity and cm < am),
                **{
                    f"{wid}_{k}": by_id[wid][k]
                    for wid in sorted(by_id)
                    for k in ("matched_bytes", "in_flight", "prefill_tokens", "decode_tokens", "queue")
                },
            }
        )
    return rows


def main():
    p = argparse.ArgumentParser(description=__doc__)
    subs = p.add_subparsers(dest="cmd", required=True)
    q = subs.add_parser("prepare")
    for name in ("tokenizer", "candidate"):
        q.add_argument(f"--{name}", required=True)
    q.add_argument("--revision")
    for name in ("rate", "seed", "measured"):
        q.add_argument(f"--{name}", type=int, required=True)
    q.add_argument("--output", type=Path, required=True)
    q.add_argument("--metadata", type=Path, required=True)
    q = subs.add_parser("replay")
    for name in ("gateway", "model", "cell"):
        q.add_argument(f"--{name}", required=True)
    q.add_argument("--trace", type=Path, required=True)
    q.add_argument("--output", type=Path, required=True)
    q = subs.add_parser("join")
    q.add_argument("--client", type=Path, required=True)
    q.add_argument("--log", type=Path, required=True)
    q.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    if args.cmd == "prepare":
        prepare(args)
    elif args.cmd == "replay":
        items = [json.loads(line) for line in args.trace.read_text().splitlines()]
        rows = asyncio.run(replay(items, args.gateway, args.model, args.cell))
        write_csv(args.output, rows)
        if any(r["outcome"] != "ok" for r in rows):
            raise SystemExit("invalid replay cell")
    else:
        logs = []
        for line in args.log.read_text().splitlines():
            try:
                logs.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        write_csv(args.output, joined(read_csv(args.client), logs))


if __name__ == "__main__":
    main()
