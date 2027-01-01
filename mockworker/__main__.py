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
    ap.add_argument("--max-running", type=int, default=0, help="requests that run at once; the rest wait (0 = all)")
    ap.add_argument("--fail-after", type=int, default=0, help="abort every stream after N tokens (0 = never)")
    ap.add_argument("--cache-blocks", type=int, default=0, help="prefix cache size in 64-token blocks (0 = no cache)")
    ap.add_argument(
        "--prefill-per-block", type=parse_duration, default=0.0, help="extra TTFT per uncached block of the prompt"
    )
    ap.add_argument(
        "--kv-events", metavar="ADDRESS", default="", help="publish cache events here: ipc://PATH or tcp://*:PORT"
    )
    ap.add_argument(
        "--kv-events-replay", metavar="ADDRESS", default="", help="answer requests for past cache events here"
    )
    ap.add_argument(
        "--kv-events-buffer", metavar="N", type=int, default=cfg.kv_events_buffer, help="past batches to keep"
    )
    args = ap.parse_args()
    if args.max_running < 0:
        ap.error("--max-running must not be negative")
    if args.cache_blocks < 0:
        ap.error("--cache-blocks must not be negative")
    if args.kv_events and not args.cache_blocks:
        ap.error("--kv-events needs --cache-blocks: without a cache there are no events")
    if args.kv_events_replay and not args.kv_events:
        ap.error("--kv-events-replay needs --kv-events")
    if args.kv_events_buffer < 1:
        ap.error("--kv-events-buffer must be at least 1")

    cfg = Config(
        model=args.model,
        ttft=args.ttft,
        itl=args.itl,
        default_tokens=args.tokens,
        max_running=args.max_running,
        fail_after=args.fail_after,
        cache_blocks=args.cache_blocks,
        prefill_per_block=args.prefill_per_block,
        kv_events=args.kv_events,
        kv_events_replay=args.kv_events_replay,
        kv_events_buffer=args.kv_events_buffer,
    )
    log = logging.getLogger("mockworker")
    server = Server(cfg, log)
    try:
        server.start()
    except ImportError as e:
        ap.error(f"--kv-events needs pyzmq and msgspec (uv sync --group events): {e}")
    except ValueError as e:
        ap.error(str(e))
    configure_logging("mockworker")
    host, port = args.listen
    log.info("listening", extra={"fields": {"addr": f"{host}:{port}", "ttft_s": cfg.ttft, "itl_s": cfg.itl}})
    uvicorn.run(
        server,
        host=host,
        port=port,
        log_config=None,  # keep our JSON logging
        access_log=False,
        lifespan="on",
        timeout_graceful_shutdown=10,
    )


if __name__ == "__main__":
    main()
