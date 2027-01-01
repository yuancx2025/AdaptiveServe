"""Breaks the running stack in one of seven known ways, and repairs it
(`make observe` first).

    python deploy/compose/drill.py run replica-dies     # break, wait for Enter, repair
    python deploy/compose/drill.py blind --draws 5      # guess from the dashboard alone
    python deploy/compose/drill.py check                # does each fault look as docs/runbook.md says?

`blind` draws at random, with repeats, and one of the cases is that nothing is
wrong. It asks for your diagnosis before it says what it did.

`check` needs nobody: it breaks the stack, asks Prometheus the dashboard's own
queries until the expected picture is there, repairs it, and waits until the
page is healthy again.

However a drill ends, Ctrl-C included, it puts the stack back to its defaults.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import runpy
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).parent
SOURCE = runpy.run_path(str(HERE / "grafana/dashboard.py"))
DASHBOARD = SOURCE["build"]()
APPEARS_WITHIN = 120  # seconds until the expected picture must be there
HOLDS_FOR = 45  # seconds after which it must still be there
HEALS_WITHIN = 180  # seconds until the page must be healthy after the repair
SETUP_SECONDS = 45  # in a blind draw, from the injection to the question


class DockerError(Exception):
    pass


def docker(*args: str, **env: str) -> str:
    done = subprocess.run(["docker", *args], env=os.environ | env, capture_output=True, text=True)
    if done.returncode:
        raise DockerError(f"docker {' '.join(args)} failed:\n{done.stderr.strip()}")
    return done.stdout.strip()


def compose(*args: str, **env: str) -> str:
    return docker("compose", "-f", str(HERE / "compose.yaml"), *args, **env)


def restart(*services: str, **env: str) -> None:
    """Recreates the services whose settings differ from what is running."""
    compose("up", "--detach", "--no-deps", "--wait", *services, **env)


def repair() -> None:
    """Back to the defaults in compose.yaml, whatever was broken and however far
    that got: starts what is stopped, and restores settings and networks."""
    try:
        restart("replica-a", "replica-b", "gateway", "load")
    except DockerError as e:
        sys.exit(f"{e}\n\nThe repair failed. Restore the stack with: make observe")


def lose_metrics() -> None:
    container = compose("ps", "--quiet", "replica-b")
    project = json.loads(docker("inspect", container))[0]["Config"]["Labels"]["com.docker.compose.project"]
    docker("network", "disconnect", f"{project}_scrape", container)


def published(service: str, port: int) -> str:
    """The address on this machine, from the running stack and not from this
    shell's variables: they may differ from those `make observe` was given."""
    return compose("port", service, str(port))


# --- reading the dashboard


PROMETHEUS = ""  # set in main()


def ask(panel: str, legend: str) -> dict[str, float]:
    """What a panel shows now: its values by replica (or "" if it has one line)."""
    expr = next(
        t["expr"]
        for p in DASHBOARD["panels"]
        if p["title"].startswith(panel)
        for t in p["targets"]
        if t["legendFormat"] == legend
    )
    data = urllib.parse.urlencode({"query": SOURCE["concrete"](expr)}).encode()
    with urllib.request.urlopen(f"http://{PROMETHEUS}/api/v1/query", data=data, timeout=5) as r:
        result = json.load(r)["data"]["result"]
    found = {s["metric"].get("worker") or s["metric"].get("reason", ""): float(s["value"][1]) for s in result}
    return {k: v for k, v in found.items() if not math.isnan(v)}


def one(panel: str, legend: str) -> float:
    return ask(panel, legend).get("", math.nan)  # every comparison with NaN is False


@dataclass(frozen=True)
class Sign:
    """One thing the dashboard should show."""

    text: str
    seen: Callable[[], bool]


A, B, EACH = "replica-a", "replica-b", "{{worker}}"


def share(replica: str) -> float:
    traffic = ask("11", EACH)
    return traffic.get(replica, 0.0) / (sum(traffic.values()) or math.nan)


def cache_gap(replica: str) -> float:
    return ask("8", f"{EACH} predicted").get(replica, math.nan) - ask("8", EACH).get(replica, math.nan)


HEALTHY = [
    Sign("within SLO at least 95%", lambda: one("Within SLO", "within SLO") >= 0.95),
    Sign("nothing overdue", lambda: one("Overdue", "overdue") == 0),
    Sign("everything served", lambda: one("Not served", "not served") == 0),
    Sign("2 replicas up", lambda: one("Replicas up", "gateway") == 2),
    Sign("2 replicas answer Prometheus", lambda: one("Replicas up", "Prometheus") == 2),
    Sign("no bugs", lambda: one("Bugs", "bugs") == 0),
    Sign("time between tokens under 40 ms", lambda: len(v := ask("6", EACH)) == 2 and max(v.values()) < 0.04),
    Sign("cache prediction within 5 points", lambda: all(abs(cache_gap(r)) < 0.05 for r in (A, B))),
    Sign("traffic between 30% and 70%", lambda: 0.3 < share(A) < 0.7),
]


@dataclass(frozen=True)
class Fault:
    what: str
    inject: Callable[[], object]
    signs: list[Sign] = field(default_factory=list)


FAULTS = {
    "replica-dies": Fault(
        "replica-b was killed",
        lambda: compose("kill", B),
        [
            Sign("replicas up: 1", lambda: one("Replicas up", "gateway") == 1),
            Sign("panel 11: all traffic on replica-a", lambda: share(A) > 0.95),
            Sign("panel 13a: replica-b does not answer", lambda: ask("13a", EACH).get(B) == 0),
        ],
    ),
    "overload": Fault(
        "the load generator sends about twice what two replicas can serve",
        lambda: restart("load", RATE="48"),
        [
            Sign("overdue requests", lambda: one("Overdue", "overdue") > 20),
            Sign("panel 1: more late than in time", lambda: one("1 ", "late") > one("1 ", "in time")),
            Sign("panel 4: requests wait on both replicas", lambda: min(waiting(A), waiting(B)) > 5),
            Sign("panel 5: queue dominates", lambda: one("5", "queue") > 3 * one("5", "prefill")),
        ],
    ),
    "overload-limited": Fault(
        "the same traffic, and the gateway gives each replica at most 18 requests",
        lambda: restart("gateway", "load", RATE="48", MAX_IN_FLIGHT="18"),
        [
            Sign("panel 1: far more rejected than late", lambda: one("1 ", "rejected") > 3 * one("1 ", "late")),
            Sign("panel 1: requests still answered in time", lambda: one("1 ", "in time") > 10),
            Sign("panel 1: nothing failed", lambda: one("1 ", "failed") == 0),
            Sign("panel 2: p95 of the first token under 1 s", lambda: one("2 ", "p95") < 1),
            Sign("panel 4: both replicas near the limit, none over", lambda: all(14 <= held(r) <= 18 for r in (A, B))),
            Sign("within SLO under 95%: a rejection is a miss", lambda: one("Within SLO", "within SLO") < 0.95),
        ],
    ),
    # Slow, but with room to spare: when its 16 slots fill up, it looks like an
    # overload. A request takes 64 * 60 ms = 3.8 s, so it can serve 4.2 per second,
    # and gets about half of the traffic. At 8 req/s that was all it could do.
    "slow-replica": Fault(
        "replica-b takes 3 times as long per token (and there is less traffic, so that its slots suffice)",
        lambda: restart(B, "load", ITL_B="60ms", RATE="6"),
        [
            Sign("panel 6: replica-b over twice as slow", lambda: ask("6", EACH)[B] > 2 * ask("6", EACH)[A]),
            Sign("panel 2: p95 of the first token still under 1 s", lambda: one("2 ", "p95") < 1),
            Sign("within SLO at least 95%", lambda: one("Within SLO", "within SLO") >= 0.95),
            Sign("replicas up: still 2", lambda: one("Replicas up", "gateway") == 2),
        ],
    ),
    "wrong-cache-map": Fault(
        "replica-a's cache is a sixth of what the gateway was told",
        lambda: restart(A, CACHE_BLOCKS_A="500"),
        [
            Sign("panel 8: replica-a hits less than predicted", lambda: cache_gap(A) > 0.05),
            Sign("panel 8: replica-b as predicted", lambda: abs(cache_gap(B)) < 0.05),
        ],
    ),
    "locality-backfires": Fault(
        "all traffic shares one prefix and the policy ignores load (queue weight 0)",
        lambda: restart("gateway", "load", QUEUE_WEIGHT="0", PREFIXES="1", RATE="15"),
        [
            Sign("panel 7 and 11: one replica has all the traffic", lambda: max(share(A), share(B)) > 0.95),
            Sign("panel 4: that replica has a queue", lambda: max(waiting(A), waiting(B)) > 5),
            Sign("panel 4: the other one is idle", lambda: min(running(A), running(B)) == 0),
            Sign("panel 9: no 'load'", lambda: ask("9", "{{reason}}").get("load", 0) == 0),
        ],
    ),
    "metrics-lost": Fault(
        "Prometheus cannot reach replica-b. Its traffic is fine",
        lose_metrics,
        [
            Sign("replicas up: 2 for the gateway", lambda: one("Replicas up", "gateway") == 2),
            Sign("replicas up: 1 for Prometheus", lambda: one("Replicas up", "Prometheus") == 1),
            Sign("panel 4b: vLLM's lines stop", lambda: ask("4b", "running") == {}),
            Sign("requests are fine", lambda: one("Within SLO", "within SLO") >= 0.95),
            Sign("nothing overdue", lambda: one("Overdue", "overdue") == 0),
            Sign("everything served", lambda: one("Not served", "not served") == 0),
        ],
    ),
}
NOTHING = "nothing-wrong"


def running(replica: str) -> float:
    return ask("4a" if replica == A else "4b", "running").get(replica, math.nan)


def waiting(replica: str) -> float:
    return ask("4a" if replica == A else "4b", "waiting").get(replica, math.nan)


def held(replica: str) -> float:
    """Requests the gateway has at this replica."""
    return ask("4a" if replica == A else "4b", "in flight (gateway)").get(replica, math.nan)


def wait_for(signs: list[Sign], limit: float) -> tuple[str, list[str]]:
    """Until all signs show at the same time. Returns how long that took and
    what came last, and what was still missing if the time ran out."""
    start, last = time.monotonic(), ""
    while True:
        missing = []
        for sign in signs:
            try:
                ok = sign.seen()
            except (OSError, KeyError, ValueError):  # no answer or no such series yet
                ok = False
            if not ok:
                missing.append(sign.text)
        took = time.monotonic() - start
        if not missing or took > limit:
            return f"{took:.0f} s{f' (last: {last})' if last else ''}", missing
        last = "; ".join(missing)
        time.sleep(2)


# --- commands


def check(names: list[str]) -> int:
    failed = 0
    _, missing = wait_for(HEALTHY, HEALS_WITHIN)
    if missing:
        sys.exit(f"the stack is not healthy to begin with: {'; '.join(missing)}")
    for name in names:
        fault = FAULTS[name]
        try:
            fault.inject()
            took, missing = wait_for(fault.signs, APPEARS_WITHIN)
            # And they stay: a fault that turns into another one was not described well.
            time.sleep(HOLDS_FOR)
            _, gone = wait_for(fault.signs, 10)
        finally:
            repair()
        seen = f"visible after {took}" if not missing else f"NOT SEEN: {'; '.join(missing)}"
        held = f"gone {HOLDS_FOR} s later: {'; '.join(gone)}" if gone else f"still there {HOLDS_FOR} s later"
        print(f"{name}: {seen}, {held}", flush=True)
        took, unhealthy = wait_for(HEALTHY, HEALS_WITHIN)
        healed = f"NOT HEALTHY: {'; '.join(unhealthy)}" if unhealthy else f"healthy again after {took}"
        print(f"{name}: {healed}", flush=True)
        failed += bool(missing or gone or unhealthy)
    return failed


def run(name: str) -> None:
    fault = FAULTS[name]
    print(f"injecting: {fault.what}")
    try:
        fault.inject()
        print("expect:\n  " + "\n  ".join(s.text for s in fault.signs))
        input("press Enter to repair ")
    finally:
        print("\nrepairing ...", flush=True)
        repair()


def blind(draws: int) -> None:
    right = 0
    for n in range(1, draws + 1):
        name = random.choice([*FAULTS, NOTHING])
        fault = FAULTS.get(name)
        print(f"\ncase {n} of {draws}: ready in {SETUP_SECONDS} s", flush=True)
        ready = time.monotonic() + SETUP_SECONDS
        try:
            if fault:
                fault.inject()
            # The same wait for every case, so that the time gives nothing away.
            time.sleep(max(0.0, ready - time.monotonic()))
            guess = input("What is wrong, and which panel says so? ")
            print(f"you said: {guess}\nit was:   {name}{': ' + fault.what if fault else ''}")
            if fault:
                print("  signs: " + "; ".join(s.text for s in fault.signs))
            right += input("did you name it? [y/n] ").strip().lower().startswith("y")
        finally:
            print("\nrepairing ...", flush=True)
            repair()
        if n < draws:
            print("the next case starts when the page is healthy", flush=True)
            wait_for(HEALTHY, HEALS_WITHIN)
    print(f"\n{right} of {draws} right")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="one fault by name").add_argument("fault", choices=list(FAULTS))
    sub.add_parser("blind", help="random cases, to diagnose").add_argument("--draws", type=int, default=5)
    c = sub.add_parser("check", help="every fault, checked by Prometheus")
    c.add_argument("fault", nargs="*", help="only these (default: all)")
    args = ap.parse_args()
    if args.command == "check" and (unknown := set(args.fault) - set(FAULTS)):
        ap.error(f"unknown fault: {', '.join(sorted(unknown))}")

    global PROMETHEUS
    try:
        PROMETHEUS = published("prometheus", 9090)
        # A drill that recreates the gateway must not move it to another port.
        os.environ["GATEWAY_PORT"] = published("gateway", 8080).rpartition(":")[2]
    except DockerError as e:
        sys.exit(f"no running stack found; start it with: make observe\n\n{e}")
    try:
        if args.command == "run":
            run(args.fault)
        elif args.command == "blind":
            blind(args.draws)
        else:
            sys.exit(1 if check(args.fault or list(FAULTS)) else 0)
    except DockerError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        sys.exit("stopped")


if __name__ == "__main__":
    main()
