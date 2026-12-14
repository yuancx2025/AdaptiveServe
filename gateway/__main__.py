"""Run the AdaptiveServe streaming gateway.

One worker, static routing, no health checks:
  python -m gateway --listen 127.0.0.1:8080 --upstream http://127.0.0.1:8000

Several workers, health-checked, routed by a policy:
  python -m gateway --listen 127.0.0.1:8080 --policy least-request \\
      --worker gpu-a=http://127.0.0.1:8001 --worker gpu-b=http://127.0.0.1:8002
"""

from __future__ import annotations

import argparse
import logging
import sys

import httpx
import uvicorn

from gateway.app import build_app
from gateway.cli import configure_logging, parse_duration, split_listen
from gateway.health import HealthMonitor
from gateway.proxy import Config, Picker, Proxy, StaticPicker, Worker
from gateway.registry import Registry
from gateway.router import POLICIES, Router

DEFAULT_UPSTREAM = "http://127.0.0.1:8000"


def parse_worker(text: str) -> Worker:
    """'gpu-a=http://127.0.0.1:8001' -> Worker. Only http(s) URLs with a host."""
    worker_id, sep, url = text.partition("=")
    worker_id = worker_id.strip()
    if not sep or not worker_id:
        raise argparse.ArgumentTypeError(f"invalid worker {text!r} (want ID=URL, e.g. gpu-a=http://127.0.0.1:8001)")
    try:
        parsed = httpx.URL(url.strip())
    except httpx.InvalidURL as e:
        raise argparse.ArgumentTypeError(f"invalid URL in worker {text!r}: {e}") from None
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise argparse.ArgumentTypeError(f"invalid URL in worker {text!r} (want http:// or https:// with a host)")
    return Worker(worker_id, parsed)


def main() -> None:
    cfg = Config()
    ap = argparse.ArgumentParser(
        prog="python -m gateway", description=__doc__.splitlines()[0], formatter_class=argparse.RawTextHelpFormatter
    )
    ap.add_argument("--listen", type=split_listen, default="127.0.0.1:8080", help="host:port to listen on")
    ap.add_argument("--upstream", help=f"single worker base URL, static routing (default {DEFAULT_UPSTREAM})")
    ap.add_argument("--worker-id", default="worker-0", help="worker ID for --upstream, in logs and X-Worker-ID")
    ap.add_argument(
        "--worker",
        type=parse_worker,
        action="append",
        default=[],
        metavar="ID=URL",
        help="a worker to route to (repeat for each); enables --policy and health checks",
    )
    ap.add_argument("--policy", choices=list(POLICIES), default="least-request", help="how to pick a --worker")
    duration = {"type": parse_duration}
    ap.add_argument("--health-interval", **duration, default=2.0, help="time between health probes of each worker")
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

    configure_logging("gateway")
    log = logging.getLogger("gateway")
    router: Router | None = None
    monitor: HealthMonitor | None = None
    picker: Picker
    if args.worker:
        try:
            registry = Registry(args.worker, fail_threshold=args.health_fail_threshold)
        except ValueError as e:
            ap.error(str(e))
        router = Router(registry, args.policy)
        monitor = HealthMonitor(registry, interval=args.health_interval, timeout=args.health_timeout)
        picker = router
        routing = {"policy": router.name, "workers": {w.id: str(w.url) for w in args.worker}}
    else:
        upstream = httpx.URL(args.upstream or DEFAULT_UPSTREAM)
        if upstream.scheme not in ("http", "https") or not upstream.host:
            log.error("invalid --upstream", extra={"fields": {"value": args.upstream}})
            sys.exit(2)
        picker = StaticPicker(Worker(args.worker_id, upstream))
        routing = {"policy": "static", "upstream": str(upstream)}

    cfg.request_timeout = args.request_timeout
    cfg.idle_timeout = args.idle_timeout
    cfg.write_timeout = args.write_timeout
    proxy = Proxy(cfg, picker, log=logging.getLogger("gateway.proxy"))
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
