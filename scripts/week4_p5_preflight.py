"""CPU-only live HTTP and replay join verification on disposable mocks."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

from benchmarks.week4_posthoc import percentile
from benchmarks.week4_replay import joined, replay


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def server(module, args, log, health):
    with log.open("w") as handle:
        proc = subprocess.Popen([sys.executable, "-m", module, *args], stdout=handle, stderr=handle)
        try:
            for _ in range(150):
                if proc.poll() is not None:
                    raise RuntimeError(f"{module} exited; see {log}")
                try:
                    if httpx.get(health, timeout=1, trust_env=False).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
            else:
                raise RuntimeError(f"{module} not ready")
            yield
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def logs(path):
    rows = []
    for line in path.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("msg") == "request finished":
            rows.append(row)
    return rows


def main(out):
    out.mkdir(parents=True, exist_ok=True)
    a, b = [f"http://127.0.0.1:{free_port()}" for _ in range(2)]
    with contextlib.ExitStack() as stack:
        for name, url in (("a", a), ("b", b)):
            stack.enter_context(
                server(
                    "mockworker",
                    ["--listen", url[7:], "--ttft", "1ms", "--itl", "1ms"],
                    out / f"mock-{name}.log",
                    url + "/health",
                )
            )
        summary = {}
        # Isolate each trial: same prompts, fresh gateway and index.
        for label, policy, gap in (
            ("least-request", "least-request", 8),
            ("affinity-only", "prefix-aware", 1000000),
            ("prefix-aware", "prefix-aware", 8),
            ("cost-aware", "cost-aware", 8),
        ):
            routes = []
            for flag in (False, True):
                url = f"http://127.0.0.1:{free_port()}"
                log = out / f"{label}-{flag}.log"
                args = [
                    "--listen",
                    url[7:],
                    "--worker",
                    f"replica-a={a}",
                    "--worker",
                    f"replica-b={b}",
                    "--policy",
                    policy,
                    "--prefix-index-bytes",
                    "768000",
                    "--affinity-load-gap",
                    str(gap),
                    "--cost-queue-weight",
                    "0.1",
                    "--health-interval",
                    "100ms",
                ]
                if flag:
                    args.append("--benchmark-route-diagnostics")
                items = [
                    dict(
                        ordinal=n,
                        at_ms=n * 80,
                        cohort="measured",
                        episode=n % 3,
                        rank=n % 3 + 1,
                        epoch=0,
                        requested=4,
                        prompt=chr(65 + n % 3) * 32768 + str(n),
                    )
                    for n in range(100)
                ]
                with server("gateway", args, log, url + "/readyz"):
                    rows = asyncio.run(replay(items, url, "mock", f"{label}-{flag}"))
                    assert all(r["outcome"] == "ok" for r in rows), rows
                    state = httpx.get(url + "/debug/workers", trust_env=False).json()
                    assert all(
                        w["in_flight"] == w["reserved_prefill_tokens"] == w["reserved_decode_tokens"] == 0
                        for w in state["workers"]
                    )
                records = sorted(logs(log), key=lambda r: r["request_id"])
                assert len(records) == len(rows)
                assert [r["request_id"] for r in records] == [r["request_id"] for r in rows]
                assert all(("route_evidence" in r) == flag for r in records)
                assert all(r["worker"] == c["worker"] for r, c in zip(records, rows, strict=True))
                assert all(chr(65 + n % 3) * 100 not in log.read_text() for n in range(3))
                p99 = percentile([r["routing_duration_ms"] for r in records], 0.99)
                assert p99 < 1, (label, flag, p99)
                if flag:
                    # mockworker reports zero prompt tokens by design; real tokenizer
                    # lengths are verified separately by prepare().
                    assert len(joined(rows, records, require_input=False)) == 100
                routes.append([r["worker"] for r in records])
                summary[f"{label}-{flag}"] = {"requests": 100, "routing_p99_ms": p99}
            # Live asynchronous scheduling may vary, so compare pure routing
            # choices with exact identical state in the mandatory unit tests.
            summary[label] = {"identical_live_routes": routes[0] == routes[1]}
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
