"""Routing evidence for cluster runs: what the gateway believes about each
worker, next to what that worker's vLLM engine reports. Standard library only.

    # 1 Hz for the whole job: one row per worker per tick
    python benchmarks/route_sampler.py sample --gateway http://127.0.0.1:20010 --out route-samples.csv

    # one /debug/workers snapshot, taken once nothing is in flight (or after 10 s)
    python benchmarks/route_sampler.py snapshot --gateway http://127.0.0.1:20010 \
        --wait-idle 10 --out routes/B_c32_r1-after.json

`sample` reads the worker list from the gateway's /debug/workers, then each
worker's /metrics. A row pairs the gateway's in-flight count for a worker (its
reservations) with the engine's running and waiting requests and KV-cache
usage. In-flight should be close to running + waiting: the difference is
requests in transit between the two. Ticks while the gateway is down (it
restarts between conditions) write nothing; a worker whose /metrics does not
answer gets empty engine columns.

`snapshot` adds each engine's prefix-cache token counters to what the gateway
says about that worker, so the gateway's predicted hits and vLLM's counted hits
for a run come from the same two files. It exits 0 when no worker has a request in flight, 3 when it wrote a
snapshot with requests still in flight after waiting, and 1 when the gateway
did not answer (no file written). summarize.py --routes reads the snapshots.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
import urllib.request
from http.client import HTTPException
from pathlib import Path

# Gauge names differ across vLLM versions: the first name present wins.
GAUGES = {
    "running": ("vllm:num_requests_running",),
    "waiting": ("vllm:num_requests_waiting",),
    "kv_usage": ("vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc"),
}
# Counters, in prompt tokens. vLLM exports them even when the cache is off.
CACHE_COUNTERS = {
    "query_tokens": ("vllm:prefix_cache_queries_total",),
    "hit_tokens": ("vllm:prefix_cache_hits_total",),
}
WORK_FIELDS = ("reserved_prefill_tokens", "reserved_decode_tokens")
FIELDS = ["unix_time", "worker", "health", "gw_in_flight", *GAUGES, *WORK_FIELDS]
FETCH_ERRORS = (OSError, HTTPException, ValueError)  # refused, timeout, HTTP error status, bad JSON

# Everything here is on loopback: ignore any proxy set in the environment.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch(url: str, timeout: float) -> bytes:
    with _opener.open(url, timeout=timeout) as r:
        return r.read()


def parse_metrics(text: str, wanted: dict[str, tuple[str, ...]] = GAUGES) -> dict[str, float | None]:
    """Reads the wanted metrics from Prometheus text. A replica runs one engine, so each
    gauge has one series; if there are several, counts add up and KV usage (a
    fraction) takes the highest. A gauge that is absent is None."""
    series: dict[str, list[float]] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        name, brace, rest = line.partition("{")
        if brace:
            rest = rest.rpartition("}")[2]
        else:
            name, _, rest = line.partition(" ")
        try:
            series.setdefault(name.strip(), []).append(float(rest.split()[0]))
        except (IndexError, ValueError):
            continue
    out: dict[str, float | None] = {}
    for column, names in wanted.items():
        values = next((series[n] for n in names if n in series), None)
        if values is None:
            out[column] = None
        else:
            out[column] = max(values) if column == "kv_usage" else sum(values)
    return out


def engine_metrics(
    worker_url: str, timeout: float, wanted: dict[str, tuple[str, ...]] = GAUGES
) -> dict[str, float | None]:
    try:
        return parse_metrics(fetch(worker_url.rstrip("/") + "/metrics", timeout).decode(), wanted)
    except FETCH_ERRORS:
        return dict.fromkeys(wanted)


def fmt(value: float | None) -> str:
    return "" if value is None else f"{value:g}"


def sample(gateway: str, out: Path, interval: float, duration: float | None, timeout: float) -> None:
    with out.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(FIELDS)
        start = time.monotonic()
        tick = 0
        gateway_up = True
        while duration is None or time.monotonic() - start < duration:
            now = time.time()
            try:
                workers = json.loads(fetch(gateway + "/debug/workers", timeout))["workers"]
            except FETCH_ERRORS as e:
                if gateway_up:  # say so once per outage, not every tick
                    print(f"{now:.3f} gateway not answering: {e}", file=sys.stderr)
                gateway_up, workers = False, []
            else:
                gateway_up = True
            for w in workers:
                gauges = engine_metrics(w["url"], timeout)
                writer.writerow([f"{now:.3f}", w["id"], w["health"], w["in_flight"], *map(fmt, gauges.values()),
                                 *(w.get(k, "") for k in WORK_FIELDS)])
            f.flush()
            # Next tick on the fixed schedule; ticks missed while slow are skipped.
            tick = max(tick + 1, math.ceil((time.monotonic() - start) / interval))
            time.sleep(max(0.0, start + tick * interval - time.monotonic()))


def snapshot(gateway: str, out: Path, wait_idle: float, timeout: float) -> int:
    deadline = time.monotonic() + wait_idle
    while True:
        try:
            data = json.loads(fetch(gateway + "/debug/workers", timeout))
        except FETCH_ERRORS as e:
            print(f"gateway did not answer: {e}", file=sys.stderr)
            return 1
        busy = {w["id"]: w["in_flight"] for w in data["workers"] if w["in_flight"]}
        if not busy or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    for w in data["workers"]:
        w["engine_cache"] = engine_metrics(w["url"], timeout, CACHE_COUNTERS)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2) + "\n")
    if busy:
        print(f"{out}: still in flight after {wait_idle:g} s: {busy}", file=sys.stderr)
        return 3
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    s = sub.add_parser("sample", help="sample every worker at a fixed interval until stopped")
    s.add_argument("--interval", type=float, default=1.0, help="seconds between ticks")
    s.add_argument("--duration", type=float, help="stop after this many seconds (default: run until killed)")
    p = sub.add_parser("snapshot", help="write one /debug/workers snapshot")
    p.add_argument("--wait-idle", type=float, default=0.0, help="wait up to this long for in-flight 0")
    for cmd in (s, p):
        cmd.add_argument("--gateway", required=True, help="gateway base URL")
        cmd.add_argument("--out", required=True, type=Path)
        cmd.add_argument("--timeout", type=float, default=1.0, help="deadline for each HTTP request")
    args = ap.parse_args()
    gateway = args.gateway.rstrip("/")
    if args.command == "sample":
        sample(gateway, args.out, args.interval, args.duration, args.timeout)
    else:
        sys.exit(snapshot(gateway, args.out, args.wait_idle, args.timeout))


if __name__ == "__main__":
    main()
