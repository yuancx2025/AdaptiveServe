"""Fails if any query on the dashboard returns nothing: `make observe-check`.

A dashboard breaks silently. A renamed metric or a wrong label is an empty
panel, not an error. This sends every query of the dashboard to the running
Prometheus and retries until each one has at least one real value (NaN does not
count), or the time is up.

Without a limit in the gateway, the limit's queries have nothing to show and are
left out. To check them too: MAX_IN_FLIGHT=18 make observe observe-check
"""

from __future__ import annotations

import argparse
import json
import math
import os
import runpy
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

DASHBOARD = runpy.run_path(str(Path(__file__).parent / "grafana/dashboard.py"))


def values(prometheus: str, expr: str) -> list[float]:
    data = urllib.parse.urlencode({"query": DASHBOARD["concrete"](expr)}).encode()
    with urllib.request.urlopen(prometheus + "/api/v1/query", data=data, timeout=5) as r:
        result = json.load(r)["data"]["result"]
    return [v for v in (float(s["value"][1]) for s in result) if not math.isnan(v)]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--prometheus", default="http://127.0.0.1:9090")
    ap.add_argument("--wait", type=float, default=120, help="seconds to keep trying")
    args = ap.parse_args()
    start = time.monotonic()
    # Annotations are not checked: they have a value only when something happened.
    left = {(p["title"], t["expr"]): "" for p in DASHBOARD["build"]()["panels"] for t in p["targets"]}
    # From the variable and not from Prometheus, which may not have scraped a restarted gateway yet.
    if os.environ.get("MAX_IN_FLIGHT", "0") == "0":
        for q in [q for q in left if DASHBOARD["LIMIT"] in q[1]]:
            print(f"skipped  {q[0]}: no limit is set (MAX_IN_FLIGHT)")
            del left[q]
    total = len(left)
    while left:
        for q in list(left):
            try:
                if values(args.prometheus, q[1]):
                    del left[q]
                else:
                    left[q] = "no data"
            except (OSError, ValueError, KeyError) as e:
                left[q] = f"{type(e).__name__}: {e}"
        if not left or time.monotonic() - start > args.wait:
            break
        time.sleep(2)
    for (title, expr), why in left.items():
        print(f"EMPTY  {title}: {why}\n       {expr}", file=sys.stderr)
    print(f"{total - len(left)} of {total} queries have data after {time.monotonic() - start:.0f} s")
    sys.exit(bool(left))


if __name__ == "__main__":
    main()
