"""Runs the dashboard's queries on made-up series with known answers:
`make observe-test` (needs Docker, for promtool).

Each case takes its query from the dashboard source. A copy would go on passing
after the panel changed.
"""

from __future__ import annotations

import json
import re
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
SOURCE = runpy.run_path(str(HERE / "grafana/dashboard.py"))
DASHBOARD = SOURCE["build"]()
IMAGE = re.search(r"image: (prom/prometheus:\S+)", (HERE / "compose.yaml").read_text())[1]
Series = dict[str, str]


def expr(panel: str, legend: str) -> str:
    """The query of a panel, found by the start of its title and its legend."""
    found = [
        t["expr"]
        for p in DASHBOARD["panels"]
        if p["title"].startswith(panel)
        for t in p["targets"]
        if t["legendFormat"] == legend
    ]
    assert len(found) == 1, f"{panel!r} {legend!r} matches {len(found)} queries"
    return SOURCE["concrete"](found[0])


def requests(outcome: str, values: str) -> Series:
    return {f'adaptiveserve_requests_total{{job="gateway",endpoint="completions",outcome="{outcome}"}}': values}


def answered(in_time: str, total: str) -> Series:
    """Answered requests: how many had a first token within 1 s, and all of them."""
    name, labels = "adaptiveserve_ttfb_seconds", 'job="gateway",worker="replica-a",reason="affinity"'
    return {
        f'{name}_bucket{{{labels},le="1.0"}}': in_time,
        f'{name}_bucket{{{labels},le="+Inf"}}': total,
        f"{name}_count{{{labels}}}": total,
    }


def worker_gauge(name: str, worker: str, values: str) -> Series:
    return {f'{name}{{job="gateway",worker="{worker}"}}': values}


def attempts(worker: str, outcome: str, values: str) -> Series:
    return {f'adaptiveserve_attempts_total{{job="gateway",worker="{worker}",outcome="{outcome}"}}': values}


# Samples are 5 s apart. '0+80x12' is 0, 80, 160, ... for 60 s; '_' is a missing
# sample; 'stale' is what Prometheus writes when a target stops answering.
CASES: list[tuple[str, Series, list[tuple[str, str, str, list[tuple[str, float]]]]]] = [
    (
        "20 of 100 requests are turned away and 80 are in time: 80%, not 100%",
        answered("0+80x12", "0+80x12") | requests("ok", "0+80x12") | requests("no_worker", "0+20x12"),
        [
            ("60s", "Within SLO", "within SLO", [("{}", 0.8)]),
            ("60s", "Not served", "not served", [("{}", 0.2)]),
            ("60s", "1 ", "in time", [("{}", 16)]),
            ("60s", "1 ", "late", [("{}", 0)]),
            ("60s", "1 ", "failed", [("{}", 4)]),
        ],
    ),
    (
        "rejected and failed requests are apart in panel 1, and together in the top line",
        answered("0+50x12", "0+50x12")
        | requests("ok", "0+50x12")
        | requests("rejected", "0+40x12")
        | requests("upstream_error", "0+10x12"),
        [
            ("60s", "1 ", "rejected", [("{}", 8)]),
            ("60s", "1 ", "failed", [("{}", 2)]),
            ("60s", "Not served", "not served", [("{}", 0.5)]),
            ("60s", "Within SLO", "within SLO", [("{}", 0.5)]),
        ],
    ),
    (
        "the limit is a line only if there is one",
        worker_gauge("adaptiveserve_worker_limit", "replica-a", "18x12")
        | worker_gauge("adaptiveserve_worker_limit", "replica-b", "0x12"),
        [
            ("60s", "4a", "limit", [('adaptiveserve_worker_limit{job="gateway",worker="replica-a"}', 18)]),
            ("60s", "4b", "limit", []),
        ],
    ),
    (
        "requests the client broke off are in the total, but not counted against the SLO",
        answered("0+50x12", "0+50x12") | requests("ok", "0+50x12") | requests("client_cancelled", "0+50x12"),
        [
            ("60s", "Within SLO", "within SLO", [("{}", 1)]),
            ("60s", "1 ", "ended by the client", [("{}", 10)]),
        ],
    ),
    (
        "throughput stays flat while every request turns late",
        answered("0+50x6 300+0x6", "0+50x13"),
        [
            ("30s", "1 ", "in time", [("{}", 10)]),
            ("30s", "1 ", "late", [("{}", 0)]),
            ("65s", "1 ", "in time", [("{}", 0)]),
            ("65s", "1 ", "late", [("{}", 10)]),
        ],
    ),
    (
        "a gateway restart sets counters back to 0: no spike and nothing negative",
        answered("1000+50x6 0+50x6", "1000+50x6 0+50x6"),
        [
            ("30s", "1 ", "in time", [("{}", 10)]),
            ("35s", "1 ", "in time", [("{}", 100 / 15)]),  # 1200, 1250, 1300, 0: grew by 100 in 15 s
            ("60s", "1 ", "in time", [("{}", 10)]),
        ],
    ),
    (
        "a replica stops answering Prometheus: its lines end and do not fall to 0",
        {
            'vllm:num_requests_running{job="vllm",worker="replica-a"}': "5x12",
            'vllm:num_requests_running{job="vllm",worker="replica-b"}': "5x6 stale _x5",
            'up{job="vllm",worker="replica-a"}': "1x12",
            'up{job="vllm",worker="replica-b"}': "1x6 0x5",
        },
        [
            ("30s", "4b", "running", [('vllm:num_requests_running{job="vllm",worker="replica-b"}', 5)]),
            ("45s", "4b", "running", []),
            ("45s", "4a", "running", [('vllm:num_requests_running{job="vllm",worker="replica-a"}', 5)]),
            ("45s", "Replicas up", "Prometheus", [("{}", 1)]),
        ],
    ),
    (
        "an idle replica is not a missing one: 0, not nothing",
        {'vllm:num_requests_running{job="vllm",worker="replica-b"}': "0x12"},
        [("45s", "4b", "running", [('vllm:num_requests_running{job="vllm",worker="replica-b"}', 0)])],
    ),
    (
        "one request, two attempts: the client was served, and the failing replica still shows",
        answered("0+50x12", "0+50x12")
        | requests("ok", "0+50x12")
        | attempts("replica-a", "ok", "0+50x12")
        | attempts("replica-b", "upstream_error", "0+50x12")
        | {'adaptiveserve_retries_total{job="gateway",first_worker="replica-b"}': "0+50x12"},
        [
            ("60s", "Within SLO", "within SLO", [("{}", 1)]),
            ("60s", "11 ", "{{worker}}", [('{worker="replica-a"}', 10), ('{worker="replica-b"}', 10)]),
            ("60s", "11 ", "{{worker}} failed", [('{worker="replica-b"}', 10)]),
            ("60s", "11 ", "{{first_worker}} retried", [('{first_worker="replica-b"}', 10)]),
        ],
    ),
    (
        "a short outage between two scrapes leaves up at 1, but the transition counter moved",
        {
            'adaptiveserve_worker_up{job="gateway",worker="replica-b"}': "1x12",
            'adaptiveserve_worker_transitions_total{job="gateway",worker="replica-b"}': "1x5 3x6",
        },
        [("30s", "annotation", "replica changed health", [('{job="gateway",worker="replica-b"}', 1)])],
    ),
    (
        "a target stops answering: marked once, with a value above 0, or Grafana draws nothing",
        {'up{job="vllm",worker="replica-b"}': "1x6 0x5"},
        [
            ("30s", "annotation", "target stopped answering", []),
            ("35s", "annotation", "target stopped answering", [('up{job="vllm",worker="replica-b"}', 1)]),
            ("40s", "annotation", "target stopped answering", []),
        ],
    ),
    (
        "a real vLLM first answers minutes after its process started, and is still marked",
        {
            'up{job="vllm",worker="replica-a"}': "0x43 1x5",
            'process_start_time_seconds{job="vllm",worker="replica-a"}': "_x43 0x5",
        },
        [
            ("215s", "annotation", "replica started", []),
            ("220s", "annotation", "replica started", [('up{job="vllm",worker="replica-a"}', 1)]),
            ("225s", "annotation", "replica started", []),
        ],
    ),
    (
        "one replica's vLLM metrics are missing: its waiting time is not blamed on the rest",
        {
            f'{name}_{part}{{job="gateway",worker="{worker}",reason="affinity"}}': values
            for name in ("adaptiveserve_ttfb_seconds",)
            for worker, seconds in (("replica-a", "0+5x12"), ("replica-b", "0+100x12"))
            for part, values in (("sum", seconds), ("count", "0+10x12"))
        }
        | {
            f'vllm:request_{phase}_time_seconds_{part}{{job="vllm",worker="replica-a"}}': values
            for phase, seconds in (("queue", "0+3x12"), ("prefill", "0+1x12"))
            for part, values in (("sum", seconds), ("count", "0+10x12"))
        }
        | {'up{job="vllm",worker="replica-a"}': "1x12", 'up{job="vllm",worker="replica-b"}': "0x12"},
        [("60s", "5 ", "the rest", [("{}", 0.1)])],  # 0.5 s, less 0.3 s and 0.1 s
    ),
]


def test_file() -> dict[str, Any]:
    annotations = {a["name"]: a["expr"] for a in DASHBOARD["annotations"]["list"]}
    return {
        "evaluation_interval": "5s",
        "fuzzy_compare": True,
        "tests": [
            {
                "name": name,
                "interval": "5s",
                "input_series": [{"series": s, "values": v} for s, v in series.items()],
                "promql_expr_test": [
                    {
                        "expr": annotations[legend] if panel == "annotation" else expr(panel, legend),
                        "eval_time": at,
                        "exp_samples": [{"labels": labels, "value": value} for labels, value in samples],
                    }
                    for at, panel, legend, samples in checks
                ],
            }
            for name, series, checks in CASES
        ],
    }


def main() -> None:
    with tempfile.TemporaryDirectory(dir=HERE) as tmp:  # under the repo: Docker Desktop shares it
        path = Path(tmp) / "queries.json"  # promtool reads YAML, and JSON is YAML
        path.write_text(json.dumps(test_file(), indent=1))
        Path(tmp).chmod(0o755)  # promtool runs as another user
        path.chmod(0o644)
        command = ["docker", "run", "--rm", "--volume", f"{tmp}:/tests:ro", "--entrypoint", "promtool", IMAGE]
        done = subprocess.run([*command, "test", "rules", "/tests/queries.json"])
    if done.returncode:
        sys.exit(done.returncode)
    print(f"{len(CASES)} cases, {sum(len(c[2]) for c in CASES)} answers correct")


if __name__ == "__main__":
    main()
