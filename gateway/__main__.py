"""Run the AdaptiveServe streaming gateway.

python -m gateway --listen 127.0.0.1:8080 --upstream http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import logging
import sys

import httpx
import uvicorn

from gateway.app import build_app
from gateway.cli import configure_logging, parse_duration, split_listen
from gateway.proxy import Config, Proxy, StaticPicker, Worker


def main() -> None:
    cfg = Config()
    ap = argparse.ArgumentParser(prog="python -m gateway", description=__doc__.splitlines()[0])
    ap.add_argument("--listen", type=split_listen, default="127.0.0.1:8080", help="host:port to listen on")
    ap.add_argument("--upstream", default="http://127.0.0.1:8000", help="worker base URL (vLLM or mockworker)")
    ap.add_argument("--worker-id", default="worker-0", help="worker ID used in logs and X-Worker-ID")
    duration = {"type": parse_duration}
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

    configure_logging("gateway")
    log = logging.getLogger("gateway")
    upstream = httpx.URL(args.upstream)
    if upstream.scheme not in ("http", "https") or not upstream.host:
        log.error("invalid --upstream", extra={"fields": {"value": args.upstream}})
        sys.exit(2)

    cfg.request_timeout = args.request_timeout
    cfg.idle_timeout = args.idle_timeout
    cfg.write_timeout = args.write_timeout
    proxy = Proxy(cfg, StaticPicker(Worker(args.worker_id, upstream)), log=logging.getLogger("gateway.proxy"))
    host, port = args.listen
    log.info("listening", extra={"fields": {"addr": f"{host}:{port}", "upstream": str(upstream)}})

    # Must stay ONE process: routing state (Weeks 2+) lives in this process's
    # memory, so never add `workers=`. uvicorn has no whole-response write
    # timeout, which is what long streams need (docs/decisions/0003).
    uvicorn.run(
        build_app(proxy),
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
