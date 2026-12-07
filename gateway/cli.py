"""Helpers shared by the gateway and mockworker command lines: duration and
address parsing, JSON logging, and the uvicorn settings both servers use."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import re
import sys

_DURATION = re.compile(r"^(\d+(?:\.\d+)?)(ms|s|m|h)?$")
_UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, None: 1.0}


def parse_duration(text: str) -> float:
    """'200ms', '60s', '10m', '1h' or a bare number of seconds -> seconds."""
    m = _DURATION.match(text.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"invalid duration {text!r} (examples: 200ms, 60s, 10m)")
    return float(m.group(1)) * _UNIT_SECONDS[m.group(2)]


def split_listen(addr: str) -> tuple[str, int]:
    """'127.0.0.1:8080' or '[::1]:8080' -> (host, port)."""
    host, sep, port = addr.rpartition(":")
    if not sep or not port.isdigit():
        raise argparse.ArgumentTypeError(f"invalid listen address {addr!r} (want host:port)")
    return host.strip("[]") or "0.0.0.0", int(port)


class JSONFormatter(logging.Formatter):
    """One JSON object per line. Structured fields come from `extra={"fields": {...}}`."""

    def __init__(self, component: str) -> None:
        super().__init__()
        self.component = component

    def format(self, record: logging.LogRecord) -> str:
        out = {
            "time": dt.datetime.fromtimestamp(record.created, dt.UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "msg": record.getMessage(),
            "component": self.component,
        }
        out.update(getattr(record, "fields", {}))
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


class _DropExpectedTruncation(logging.Filter):
    """uvicorn logs an error whenever an app returns mid-stream. For us that is
    the deliberate way to truncate a stream (the request log already records
    it with its request ID and outcome), so drop the duplicate."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.getMessage() != "ASGI callable returned without completing response."


def configure_logging(component: str, level: int = logging.INFO) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JSONFormatter(component))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    logging.getLogger("uvicorn.error").addFilter(_DropExpectedTruncation())
    # httpx logs every upstream request at INFO; the proxy's own line per
    # request already covers it (with the request ID).
    logging.getLogger("httpx").setLevel(logging.WARNING)
