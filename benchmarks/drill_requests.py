"""What each request of a failure drill met, from the gateway's private log.

    python benchmarks/drill_requests.py gateway-drill_kill.log --since 1798711200 -o drill_kill-requests.csv

Server logs are never published. This keeps a short list of fields per request and
per health change, none of which can hold a prompt, a path or a request ID, and
prints the counts that the report needs.
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

FIELDS = ("unix_time", "event", "worker", "status", "outcome", "attempts", "first_worker", "truncated", "route_reason",
          "duration_ms", "ttfb_ms", "from", "to", "reason")  # fmt: skip
EVENTS = {"request finished": "request", "worker health changed": "health"}


def rows(log: Path, since: float = 0.0) -> list[dict[str, object]]:
    out = []
    for line in log.read_text().splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # not one of the gateway's own lines
        if (event := EVENTS.get(entry.get("msg", ""))) is None:
            continue
        at = datetime.fromisoformat(entry["time"]).timestamp()
        if at < since:
            continue  # the warm-up
        row = {k: entry[k] for k in FIELDS if k in entry}
        if event == "health":
            # A failed probe's reason can hold an address. "refused" is the one that matters.
            row["reason"] = entry["reason"] if entry["reason"] == "refused" else "probe"
        out.append({**row, "event": event, "unix_time": round(at, 3)})
    return out


def summary(table: list[dict[str, object]]) -> dict[str, object]:
    requests = [r for r in table if r["event"] == "request"]
    down = [r for r in table if r["event"] == "health" and r["to"] == "down"]
    return {
        "requests": len(requests),
        "by_status_and_outcome": dict(
            sorted(Counter(f"{r['status']} {r['outcome']}{' cut' if r['truncated'] else ''}" for r in requests).items())
        ),
        "answered_by_a_second_worker": sum(r.get("attempts") == 2 and r["outcome"] == "ok" for r in requests),
        "worker_down": [{"worker": r["worker"], "unix_time": r["unix_time"], "reason": r["reason"]} for r in down],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("log", type=Path)
    ap.add_argument("--since", type=float, default=0.0, help="leave out what happened before this Unix time")
    ap.add_argument("-o", "--output", type=Path, required=True)
    args = ap.parse_args()
    table = rows(args.log, args.since)
    with args.output.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(table)
    print(json.dumps(summary(table), indent=2))


if __name__ == "__main__":
    main()
