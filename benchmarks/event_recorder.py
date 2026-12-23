"""Records the cache events that vLLM replicas publish, for the offline replay.

    python -m benchmarks.event_recorder --out runs/X/frames.jsonl \
        --worker a=ipc:///tmp/kv/a.pub,ipc:///tmp/kv/a.rep --worker b=...

Start it before the traffic and stop it with SIGINT or SIGTERM. It listens with
the gateway's own listener (gateway.kvevents), so each batch is written once
and in order, lost ones are fetched again, and an engine that restarts is
followed: its batches are numbered from 0 again. received_at is this machine's
clock, which the gateway's log uses too. A batch that came with a replay has the
time of the replay.

The frames contain prompts, so the file is private to you and belongs in runs/.
Exits 1 if batches are missing, or if they came so late that their times are
wrong. An engine that died is the exception: what it sent last can be missing,
and nobody is left to ask.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
from collections import Counter
from dataclasses import replace

from gateway.__main__ import parse_events
from gateway.kvevents import Endpoint, EventFeed, Frame, Timing, frame_line
from gateway.observed import ObservedIndex


async def record(endpoints: dict[str, Endpoint], out: str, stop: asyncio.Event, timing: Timing | None = None) -> bool:
    """Records until `stop` is set. True if the recording can be used."""
    # Without token bytes the index stays empty: here only the listener matters.
    index, batches = ObservedIndex(endpoints, {}), Counter[str]()
    expected = Counter[tuple[str, int]]()  # the next number of each engine process
    lost, failed, late = set[str](), set[str](), set[str]()
    # Without patience `trusted` says whether the last question was answered.
    timing = replace(timing or Timing(), silence=0)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(fd, "w", buffering=1) as f:

        def write(frame: Frame) -> None:
            f.write(frame_line(frame))
            batches[frame.worker] += 1
            # Noted here and not at the end, when all may be fine again.
            state = index.snapshot(frame.worker)
            if not state["complete"]:
                lost.add(frame.worker)
            if not state.get("live", True):
                late.add(frame.worker)
            process = frame.worker, index.generation(frame.worker)
            if frame.seq < expected[process]:
                failed.add(frame.worker)  # the listener had to start again
            expected[process] = frame.seq + 1

        feed = EventFeed(index, endpoints, timing, tap=write)
        await feed.start()
        await stop.wait()
        # For one more check that no batch was lost. It begins when nothing has
        # come for `quiet`, and gives up after `answer`.
        await asyncio.sleep(1.1 * (timing.quiet + timing.answer))
        states = {worker: index.snapshot(worker) for worker in endpoints}
        await feed.aclose()
    complete = True
    for worker, state in states.items():
        problem = ""
        if not state["trusted"]:
            problem = ", INCOMPLETE: the last check for missing batches failed"
        elif worker in failed:
            problem = ", INCOMPLETE: a batch could not be read, and some are here twice"
        elif worker in lost:
            problem = ", INCOMPLETE: the engine no longer had some batches"
        elif worker in late:
            problem = ", LATE: batches came only with replays, so their times are wrong"
        elif state["generation"]:
            print(f"{worker}: what an engine sent last before it died cannot be checked", flush=True)
        complete &= not problem
        print(f"{worker}: {batches[worker]} batches, {state['generation']} engine restarts{problem}", flush=True)
    return complete


async def _until_stopped(endpoints: dict[str, Endpoint], out: str) -> bool:
    stop = asyncio.Event()
    for s in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(s, stop.set)
    return await record(endpoints, out, stop)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument(
        "--worker", type=parse_events, action="append", required=True, metavar="ID=EVENTS,REPLAY", help="repeatable"
    )
    p.add_argument("--out", required=True, help="a new file")
    args = p.parse_args()
    addresses = {address for _, pair in args.worker for address in pair}
    if len(dict(args.worker)) < len(args.worker) or len(addresses) < 2 * len(args.worker):
        p.error("--worker has the same ID or address twice")
    if os.path.exists(args.out):
        p.error(f"{args.out} exists already")
    endpoints = {worker: Endpoint(*addresses) for worker, addresses in args.worker}
    sys.exit(0 if asyncio.run(_until_stopped(endpoints, args.out)) else 1)


if __name__ == "__main__":
    main()
