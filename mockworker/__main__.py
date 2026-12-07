"""Run the CPU-only fake inference server.

python -m mockworker --listen 127.0.0.1:8000 --ttft 200ms --itl 20ms
"""

from __future__ import annotations

import argparse
import logging

import uvicorn

from gateway.cli import configure_logging, parse_duration, split_listen
from mockworker.server import Config, Server


def main() -> None:
    cfg = Config()
    ap = argparse.ArgumentParser(prog="python -m mockworker", description=__doc__.splitlines()[0])
    ap.add_argument("--listen", type=split_listen, default="127.0.0.1:8000", help="host:port to listen on")
    ap.add_argument("--model", default=cfg.model, help="model name to report")
    ap.add_argument("--ttft", type=parse_duration, default=cfg.ttft, help="delay before the first token")
    ap.add_argument("--itl", type=parse_duration, default=cfg.itl, help="delay between tokens")
    ap.add_argument("--tokens", type=int, default=cfg.default_tokens, help="tokens when max_tokens is unset")
    ap.add_argument("--fail-after", type=int, default=0, help="abort every stream after N tokens (0 = never)")
    args = ap.parse_args()

    cfg = Config(model=args.model, ttft=args.ttft, itl=args.itl, default_tokens=args.tokens, fail_after=args.fail_after)
    configure_logging("mockworker")
    log = logging.getLogger("mockworker")
    host, port = args.listen
    log.info("listening", extra={"fields": {"addr": f"{host}:{port}", "ttft_s": cfg.ttft, "itl_s": cfg.itl}})
    uvicorn.run(
        Server(cfg, log),
        host=host,
        port=port,
        log_config=None,  # keep our JSON logging
        access_log=False,
        lifespan="off",
        timeout_graceful_shutdown=10,
    )


if __name__ == "__main__":
    main()
