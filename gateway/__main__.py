"""Run the AdaptiveServe streaming gateway.

One worker, static routing, no health checks:
  python -m gateway --listen 127.0.0.1:8080 --upstream http://127.0.0.1:8000

Several workers, health-checked, routed by a policy:
  python -m gateway --listen 127.0.0.1:8080 --policy least-request \\
      --worker gpu-a=http://127.0.0.1:8001 --worker gpu-b=http://127.0.0.1:8002

The same, following each worker's prefix cache (192,000 tokens of KV cache):
  python -m gateway --policy prefix-aware --prefix-index-bytes 768000 --worker ... --worker ...
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import re

import httpx
import uvicorn

from gateway.app import build_app
from gateway.cli import configure_logging, parse_duration, split_listen
from gateway.health import HealthMonitor
from gateway.kvindex import PrefixIndex
from gateway.proxy import Config, Picker, Proxy, StaticPicker, Worker
from gateway.registry import Registry
from gateway.router import NEEDS_INDEX, POLICIES, Affinity, Router

DEFAULT_UPSTREAM = "http://127.0.0.1:8000"


def parse_worker_id(value: str) -> str:
    if not re.fullmatch(r"[!-~]+", value):
        raise argparse.ArgumentTypeError("worker ID must contain only visible ASCII without whitespace")
    return value


def parse_base_url(value: str) -> httpx.URL:
    value = value.strip()
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise argparse.ArgumentTypeError("worker base URL must be an absolute HTTP(S) URL with a host") from None
    if url.scheme not in ("http", "https") or not url.host:
        raise argparse.ArgumentTypeError("worker base URL must be an absolute HTTP(S) URL with a host")
    # Normalization can erase empty userinfo, queries and fragments.
    authority = value.partition("://")[2].partition("/")[0]
    if "@" in authority or "?" in value or "#" in value:
        raise argparse.ArgumentTypeError("worker base URL cannot include credentials, a query or a fragment")
    return url


def parse_worker(text: str) -> Worker:
    worker_id, sep, url = text.partition("=")
    if not sep:
        raise argparse.ArgumentTypeError("expected ID=URL, e.g. gpu-a=http://127.0.0.1:8001")
    return Worker(parse_worker_id(worker_id), parse_base_url(url))


def main() -> None:
    cfg = Config()
    ap = argparse.ArgumentParser(
        prog="python -m gateway", description=__doc__.splitlines()[0], formatter_class=argparse.RawTextHelpFormatter
    )
    ap.add_argument("--listen", type=split_listen, default="127.0.0.1:8080", help="host:port to listen on")
    ap.add_argument(
        "--upstream", type=parse_base_url, help=f"single worker base URL, static routing (default {DEFAULT_UPSTREAM})"
    )
    ap.add_argument(
        "--worker-id",
        type=parse_worker_id,
        default="worker-0",
        help="worker ID for --upstream, in logs and X-Worker-ID",
    )
    ap.add_argument(
        "--worker",
        type=parse_worker,
        action="append",
        default=[],
        metavar="ID=URL",
        help="a worker to route to (repeat for each); enables --policy and health checks",
    )
    ap.add_argument("--policy", choices=list(POLICIES), default="least-request", help="how to pick a --worker")
    ap.add_argument(
        "--prefix-index-bytes",
        type=int,
        default=0,
        metavar="N",
        help="track which prompts each --worker probably has cached, up to N bytes of prompt per worker:\n"
        "its KV cache size in tokens, times about 4 (0 = off; prefix policies need it)",
    )
    affinity = Affinity()
    ap.add_argument(
        "--affinity-load-gap",
        type=int,
        default=affinity.load_gap,
        metavar="N",
        help="prefix-aware: go elsewhere when the matching worker has N more requests in flight",
    )
    ap.add_argument(
        "--affinity-min-match-bytes",
        type=int,
        default=affinity.min_match_bytes,
        metavar="N",
        help="prefix policies: ignore shared prefixes shorter than this",
    )
    duration = {"type": parse_duration}
    ap.add_argument("--health-interval", **duration, default=2.0, help="pause after a health probe round")
    ap.add_argument("--health-timeout", **duration, default=1.0, help="deadline for one health probe")
    ap.add_argument(
        "--health-fail-threshold", type=int, default=2, help="failed probes in a row that take a worker out"
    )
    ap.add_argument(
        "--request-timeout", **duration, default=cfg.request_timeout, help="cap on one request, streaming included"
    )
    ap.add_argument(
        "--idle-timeout", **duration, default=cfg.idle_timeout, help="cancel upstream after this long without bytes"
    )
    ap.add_argument(
        "--write-timeout", **duration, default=cfg.write_timeout, help="deadline for each write to the client"
    )
    args = ap.parse_args()
    if args.worker and args.upstream:
        ap.error("use either --upstream or --worker, not both")
    if args.health_interval <= 0 or args.health_timeout <= 0:
        ap.error("--health-interval and --health-timeout must be positive")
    if args.prefix_index_bytes and not args.worker:
        ap.error("--prefix-index-bytes needs --worker")
    if args.policy in NEEDS_INDEX and not args.prefix_index_bytes:
        ap.error(f"--policy {args.policy} needs --prefix-index-bytes (a replica's KV cache size in tokens, times 4)")

    router: Router | None = None
    monitor: HealthMonitor | None = None
    picker: Picker
    if args.worker:
        try:
            registry = Registry(args.worker, fail_threshold=args.health_fail_threshold)
            index = None
            if args.prefix_index_bytes:
                index = PrefixIndex([w.id for w in args.worker], args.prefix_index_bytes)
            affinity = Affinity(args.affinity_load_gap, args.affinity_min_match_bytes)
            router = Router(registry, args.policy, index, affinity)
        except ValueError as e:
            ap.error(str(e))
        monitor = HealthMonitor(registry, interval=args.health_interval, timeout=args.health_timeout)
        picker = router
        routing = {"policy": router.name, "workers": {w.id: str(w.url) for w in args.worker}}
        if index is not None:
            routing["prefix_index_bytes"] = args.prefix_index_bytes
        if args.policy in NEEDS_INDEX:
            routing["affinity"] = dataclasses.asdict(affinity)
    else:
        upstream = args.upstream or httpx.URL(DEFAULT_UPSTREAM)
        picker = StaticPicker(Worker(args.worker_id, upstream))
        routing = {"policy": "static", "upstream": str(upstream)}

    configure_logging("gateway")
    log = logging.getLogger("gateway")
    cfg.request_timeout = args.request_timeout
    cfg.idle_timeout = args.idle_timeout
    cfg.write_timeout = args.write_timeout
    proxy = Proxy(cfg, picker, log=logging.getLogger("gateway.proxy"), policy=routing["policy"])
    host, port = args.listen
    log.info("listening", extra={"fields": {"addr": f"{host}:{port}", **routing}})

    # Must stay ONE process: routing state lives in this process's memory, so
    # never add `workers=`. uvicorn has no whole-response write timeout, which
    # is what long streams need (docs/decisions/0003).
    uvicorn.run(
        build_app(proxy, router, monitor),
        host=host,
        port=port,
        log_config=None,  # keep our JSON logging
        access_log=False,  # the proxy logs one line per request itself
        lifespan="on",
        timeout_keep_alive=120,  # idle keep-alive connections between requests
        # Slurm sends SIGTERM when a job ends: drain streams for up to 30 s.
        timeout_graceful_shutdown=30,
    )


if __name__ == "__main__":
    main()
