"""Writes dashboards/adaptiveserve.json: `make dashboard`.

The dashboard is written here and not in the browser because 13 panels of
Grafana JSON cannot be reviewed. tests/unit/test_dashboard.py fails if the JSON
is out of date. To try a change, edit the panel in the browser (it cannot be
saved there), then write it here.

What each panel is for: docs/plans/week6-observability.md. What to do when one
looks wrong: docs/runbook.md.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

OUT = Path(__file__).parent / "dashboards" / "adaptiveserve.json"
SOURCE = {"type": "prometheus", "uid": "prometheus"}
RATE = "$__rate_interval"
SCRAPE_SECONDS = 5  # scrape_interval in prometheus.yml, timeInterval in the data source
REPLICAS = ("replica-a", "replica-b")  # worker IDs, here and in the Slurm jobs
SLOTS = 16  # vLLM's --max-num-seqs in our setup, and the mock's --max-running

# Checked with a color-blindness validator. Red and orange, the obvious pair for
# failed and late, are hard to tell apart even with full color vision.
IN_TIME, LATE, FAILED, NEUTRAL = "#338ced", "#d28e05", "#c9184a", "#878787"
REJECTED = "#a5d2e1"  # what the limit does: `rejected`, and the route reason `spill`
REPLICA_COLORS = dict(zip(REPLICAS, ("#9887ef", "#00a888"), strict=True))

Json = dict[str, Any]

# --- queries

# Requests that ended the way they did because of the client. They say nothing
# about how well the system works, so no share is taken of them.
CLIENTS_DOING = "bad_request|upstream_4xx|client_cancelled|cancelled"
SERVED = 'endpoint!="other"'  # completions and chat; not /v1/models
NOT_OK = ',outcome!="ok"'


def rate(metric: str, labels: str = "", window: str = RATE) -> str:
    return f"rate({metric}{{{labels}}}[{window}])" if labels else f"rate({metric}[{window}])"


def mean(histogram: str, by: str = "", window: str = RATE) -> str:
    """Exact, unlike a percentile, and means can be subtracted from each other."""
    group = f" by ({by})" if by else ""
    total, count = (f"sum{group} ({rate(histogram + suffix, '', window)})" for suffix in ("_sum", "_count"))
    return f"{total} / {count}"


def mean_where_vllm_answers(histogram: str) -> str:
    """The mean over the replicas whose vLLM metrics we have, to subtract those from it."""
    total, count = (
        f"sum(sum by (worker) ({rate(histogram + suffix)}) and on (worker) up{{job=\"vllm\"}} == 1)"
        for suffix in ("_sum", "_count")
    )
    return f"{total} / {count}"


def finished(outcomes: str) -> str:
    return f"sum({rate('adaptiveserve_requests_total', f'{SERVED},outcome{outcomes}')})"


TTFB = "adaptiveserve_ttfb_seconds"
# Prometheus 3 stores the bound 1 as "1.0"; le="1" would match nothing.
IN_TIME_BUCKET = 'le="1.0"'
ANSWERED_IN_TIME = f"sum({rate(TTFB + '_bucket', IN_TIME_BUCKET)})"
ANSWERED = f"sum({rate(TTFB + '_count')})"
COUNTED = finished(f'!~"{CLIENTS_DOING}"')
NOT_SERVED = finished(f'!~"ok|{CLIENTS_DOING}"')
FAILURES = finished(f'!~"ok|rejected|{CLIENTS_DOING}"')


# A gateway without a limit exports 0, which would be a line at the bottom.
LIMIT = "adaptiveserve_worker_limit"


def limit(labels: str) -> str:
    return f"{LIMIT}{{{labels}}} > 0"


def query(expr: str, legend: str, **extra: Any) -> Json:
    return {"expr": expr, "legendFormat": legend, **extra}


def per_replica(expr: str, suffix: str = "") -> Json:
    return query(expr, "{{worker}}" + suffix)


# --- panels


def style(name: str, *, regex: bool = False, color: str | None = None, **custom: Any) -> Json:
    """How the series with this name (or matching this pattern) is drawn."""
    properties: list[Json] = [{"id": f"custom.{k}", "value": v} for k, v in custom.items()]
    if color:
        properties.append({"id": "color", "value": {"mode": "fixed", "fixedColor": color}})
    # Without the slashes Grafana matches a pattern against the whole name only.
    matcher = {"id": "byRegexp", "options": f"/{name}/"} if regex else {"id": "byName", "options": name}
    return {"matcher": matcher, "properties": properties}


DASHED = {"fill": "dash", "dash": [8, 6]}
DOTTED = {"fill": "dot", "dash": [2, 6]}
REPLICA_STYLES = tuple(style(f"^{r}", regex=True, color=c) for r, c in REPLICA_COLORS.items())
HIDE_ALL_ZERO = {
    "matcher": {"id": "byValue", "options": {"reducer": "allIsZero", "op": "gte", "value": 0}},
    "properties": [{"id": "custom.hideFrom", "value": {"legend": True, "tooltip": True, "viz": False}}],
}


def timeseries(
    title: str,
    question: str,
    trouble: str,
    targets: list[Json],
    *,
    unit: str = "short",
    stack: bool = False,
    line: float | None = None,
    styles: tuple[Json, ...] = (),
    **custom: Any,
) -> Json:
    drawing: Json = {
        "lineWidth": 0 if stack else 2,
        "fillOpacity": 80 if stack else 0,
        "stacking": {"mode": "normal" if stack else "none", "group": "A"},
        "showPoints": "never",
        "spanNulls": False,  # a gap is missing data and must not look like a line
        **custom,
    }
    thresholds: Json = {"mode": "absolute", "steps": [{"color": NEUTRAL, "value": None}]}
    if line is not None:
        drawing["thresholdsStyle"] = {"mode": "dashed"}
        thresholds["steps"].append({"color": NEUTRAL, "value": line})
    return {
        "type": "timeseries",
        "title": title,
        "description": f"{question}\n\nTrouble: {trouble}",
        "targets": targets,
        "fieldConfig": {
            "defaults": {"unit": unit, "min": 0, "custom": drawing, "thresholds": thresholds},
            "overrides": list(styles),
        },
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "desc"},
        },
    }


def stat(
    title: str,
    question: str,
    trouble: str,
    targets: list[Json],
    steps: list[tuple[float | None, str]],
    *,
    unit: str = "short",
    decimals: int | None = None,
    text_mode: str = "auto",
) -> Json:
    """One value: what is true at the end of the page's time range. An instant
    query, because the last point of a range is still there after its data
    stopped: a dead gateway would go on showing its last good number."""
    defaults: Json = {
        "unit": unit,
        # Gray, or a missing number would have the color of a good one. NaN is 0 / 0: no requests.
        "mappings": [
            {"type": "special", "options": {"match": "null+nan", "result": {"text": "No data", "color": NEUTRAL}}}
        ],
        "thresholds": {"mode": "absolute", "steps": [{"value": v, "color": c} for v, c in steps]},
    }
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "type": "stat",
        "title": title,
        "description": f"{question}\n\nTrouble: {trouble}\n\n"
        "This is the last moment of the page's time range (shares cover about 20 s), not an average over it. "
        "For a finished run, read panel 1.",
        "targets": [{**t, "instant": True, "range": False} for t in targets],
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {
            "reduceOptions": {"calcs": ["last"], "fields": "", "values": False},
            "colorMode": "value",
            "graphMode": "none",
            "textMode": text_mode,
        },
    }


def replica_table() -> Json:
    """One row per replica. Each query returns one value per worker; Grafana
    joins them on that label and names the columns here."""
    window = "1m"
    columns: list[tuple[str, str, str]] = [
        (
            "Traffic",
            "percentunit",
            f"sum by (worker) ({rate('adaptiveserve_attempts_total', '', window)})"
            f" / scalar(sum({rate('adaptiveserve_attempts_total', '', window)}))",
        ),
        (
            "Cache hits",
            "percentunit",
            f"sum by (worker) ({rate('vllm:prefix_cache_hits_total', '', window)})"
            f" / sum by (worker) ({rate('vllm:prefix_cache_queries_total', '', window)})",
        ),
        ("Running", "short", "sum by (worker) (vllm:num_requests_running)"),
        ("Waiting", "short", "sum by (worker) (vllm:num_requests_waiting)"),
        ("Reserved tokens", "short", "sum by (worker) (adaptiveserve_worker_reserved_tokens)"),
        ("In queue", "s", mean("vllm:request_queue_time_seconds", "worker", window)),
        ("First token", "s", mean(TTFB, "worker", window)),
        ("Between tokens", "s", mean("vllm:inter_token_latency_seconds", "worker", window)),
    ]
    refs = [chr(ord("A") + i) for i in range(len(columns))]
    return {
        "type": "table",
        "title": "7 Replicas side by side (means over the last minute)",
        "description": "Does following the cache pay off, or does it pile requests onto one replica?\n\n"
        "Trouble: the replica with the most traffic has the best cache hits and the slowest first token.",
        "targets": [
            query(expr, "", refId=ref, instant=True, range=False, format="table")
            for ref, (_, _, expr) in zip(refs, columns, strict=True)
        ],
        "transformations": [
            {"id": "joinByField", "options": {"byField": "worker", "mode": "outer"}},
            {
                "id": "organize",
                "options": {
                    "excludeByName": {"Time": True, **{f"Time {i}": True for i in range(1, len(columns) + 1)}},
                    "renameByName": {
                        "worker": "Replica",
                        **{f"Value #{ref}": name for ref, (name, _, _) in zip(refs, columns, strict=True)},
                    },
                },
            },
        ],
        "fieldConfig": {
            "defaults": {
                "noValue": "–",
                # 0 / 0: this replica had no request in the last minute.
                "mappings": [{"type": "special", "options": {"match": "null+nan", "result": {"text": "–"}}}],
                "custom": {"align": "right"},
            },
            "overrides": [
                {
                    "matcher": {"id": "byName", "options": name},
                    "properties": [{"id": "unit", "value": unit}, {"id": "decimals", "value": 0 if unit != "s" else 2}],
                }
                for name, unit, _ in columns
            ]
            + [style("Replica", align="left")],
        },
        "options": {"showHeader": True, "cellHeight": "sm"},
    }


def targets_up() -> Json:
    return {
        "type": "state-timeline",
        "title": "13a Targets answering",
        "description": "Is a quiet panel an idle system, or one whose metrics are missing?\n\n"
        "Trouble: any target that is not answering. Its vLLM lines stop; they do not fall to 0.",
        "targets": [
            query('up{job="gateway"}', "gateway"),
            query('up{job="vllm"}', "{{worker}}"),
        ],
        "fieldConfig": {
            "defaults": {
                "custom": {"fillOpacity": 80, "lineWidth": 0},
                "mappings": [
                    {
                        "type": "value",
                        "options": {
                            "0": {"text": "no answer", "color": FAILED},
                            "1": {"text": "answering", "color": IN_TIME},
                        },
                    }
                ],
            },
            "overrides": [],
        },
        "options": {"showValue": "never", "rowHeight": 0.8, "legend": {"showLegend": True, "placement": "bottom"}},
    }


def replica_load(replica: str, letter: str) -> Json:
    one = f'worker="{replica}"'
    area = {"fillOpacity": 60, "lineWidth": 0, "stacking": {"mode": "normal", "group": "engine"}}
    return timeseries(
        f"4{letter} Load on {replica}",
        "Is this replica full? Areas: what vLLM runs and what waits. Lines: what the gateway sent and has not "
        f"finished, and how many of those have waited over 1 s for a first token. Dashed: {SLOTS} slots. "
        "Dotted: the most the gateway may send (--max-in-flight), if there is a limit.",
        "waiting above 0 for long, or one replica full beside an idle one. In flight above the limit is a bug.",
        [
            query(f"vllm:num_requests_running{{{one}}}", "running"),
            query(f"vllm:num_requests_waiting{{{one}}}", "waiting"),
            query(f"adaptiveserve_worker_in_flight{{{one}}}", "in flight (gateway)"),
            query(f"adaptiveserve_worker_overdue_requests{{{one}}}", "overdue"),
            query(limit(one), "limit"),
        ],
        line=SLOTS,
        styles=(
            style("running", color=IN_TIME, **area),
            style("waiting", color=LATE, **area),
            style("in flight (gateway)", color="text"),
            style("overdue", color=FAILED),
            style("limit", color=REJECTED, lineStyle=DOTTED),
        ),
    )


QUEUE = mean("vllm:request_queue_time_seconds")
PREFILL = mean("vllm:request_prefill_time_seconds")
CACHE_WINDOW = "2m"  # vLLM counts a prompt when it starts it, the gateway when it sends it


def cache_share(hits: str, total: str) -> str:
    return f"sum by (worker) ({rate(hits, '', CACHE_WINDOW)}) / sum by (worker) ({rate(total, '', CACHE_WINDOW)})"


def row(title: str) -> Json:
    return {"type": "row", "title": title, "collapsed": False, "panels": [], "targets": []}


GOOD, WATCH, BAD = IN_TIME, LATE, FAILED

# Each line of the page: its height, and its panels with their widths (of 24).
LAYOUT: list[tuple[int, list[tuple[int, Json]]]] = [
    (
        4,
        [
            (
                4,
                stat(
                    "Within SLO",
                    "What share of all requests got a first token within 1 s and a complete answer? "
                    "Rejected and failed requests count as misses. Requests the client broke off do not count. Without "
                    "stream: true the first byte is the whole answer, so such requests read as late.",
                    "under 95%.",
                    [query(f"{ANSWERED_IN_TIME} / {COUNTED}", "within SLO")],
                    [(None, BAD), (0.95, WATCH), (0.99, GOOD)],
                    unit="percentunit",
                    decimals=0,
                ),
            ),
            (
                4,
                stat(
                    "Overdue now",
                    "How many requests are at a replica right now, over 1 s old and without a first token? "
                    "Every latency panel lags, because a request is counted when it ends. This does not.",
                    "above 0 for long.",
                    [query("sum(adaptiveserve_worker_overdue_requests)", "overdue")],
                    [(None, GOOD), (1, WATCH), (5, BAD)],
                ),
            ),
            (
                4,
                stat(
                    "Not served",
                    "What share of requests was turned away or failed?",
                    "above 1%.",
                    [query(f"{NOT_SERVED} / {COUNTED}", "not served")],
                    [(None, GOOD), (0.001, WATCH), (0.01, BAD)],
                    unit="percentunit",
                    decimals=1,
                ),
            ),
            (
                4,
                stat(
                    "Replicas up",
                    "How many replicas does the gateway send requests to, and how many answer Prometheus?",
                    "fewer than 2, or the two numbers disagree.",
                    [
                        query("sum(adaptiveserve_worker_up)", "gateway"),
                        query('sum(up{job="vllm"})', "Prometheus"),
                    ],
                    [(None, BAD), (len(REPLICAS), GOOD)],
                ),
            ),
            (
                4,
                stat(
                    "Bugs seen",
                    "Internal errors, and releases that did not match a reservation, since the gateway started.",
                    "anything but 0. Search the gateway's log for level ERROR.",
                    [
                        query(
                            'sum(adaptiveserve_requests_total{outcome=~"internal_error|unset"})'
                            " + sum(adaptiveserve_ledger_corrections_total)",
                            "bugs",
                        )
                    ],
                    [(None, GOOD), (1, BAD)],
                ),
            ),
            (
                4,
                stat(
                    "Policy, limit",
                    "Which routing policy is the gateway running, and how many requests may each replica hold?",
                    "not what you meant to run.",
                    [query("adaptiveserve_info", "{{policy}}, limit {{max_in_flight}}")],
                    [(None, "text")],
                    text_mode="name",
                ),
            ),
        ],
    ),
    (1, [(24, row("Clients: are they fine?"))]),
    (
        8,
        [
            (
                8,
                timeseries(
                    "1 What happened to requests",
                    "How did the requests that finished end? In time: complete, first token within 1 s.",
                    "'late' grows while the total stays flat, although throughput looks healthy. With a limit, "
                    "'rejected' grows instead and 'in time' holds.",
                    [
                        query(ANSWERED_IN_TIME, "in time"),
                        query(f"{ANSWERED} - {ANSWERED_IN_TIME}", "late"),
                        query(finished('="rejected"'), "rejected"),
                        query(FAILURES, "failed"),
                        query(finished(f'=~"{CLIENTS_DOING}"'), "ended by the client"),
                    ],
                    unit="reqps",
                    stack=True,
                    styles=(
                        style("in time", color=IN_TIME),
                        style("late", color=LATE),
                        style("rejected", color=REJECTED),
                        style("failed", color=FAILED),
                        style("ended by the client", color=NEUTRAL),
                    ),
                ),
            ),
            (
                8,
                timeseries(
                    "2 Time to first token",
                    "How long did answered requests wait? Requests that failed are not in here, so read it next to 1. "
                    "A request without stream: true gets its first byte with the whole answer and reads as slow. "
                    "Dashed: the 1 s objective. Bucket error is up to about 16%, so do not compare policies with it.",
                    "p95 leaves p50 behind.",
                    [
                        query(f"histogram_quantile({q}, sum by (le) ({rate(TTFB + '_bucket')}))", name)
                        for q, name in ((0.99, "p99"), (0.95, "p95"), (0.5, "p50"))
                    ],
                    unit="s",
                    line=1.0,
                    styles=(
                        style("p99", color=NEUTRAL),
                        style("p95", color=IN_TIME),
                        style("p50", color=IN_TIME, lineStyle=DASHED),
                    ),
                ),
            ),
            (
                8,
                timeseries(
                    "3 Not served, by reason",
                    "Why did requests not get an answer? Outcomes are the gateway's own (docs/runbook.md lists them).",
                    "upstream_error is one replica, no_worker is all of them, internal_error is a bug. "
                    "rejected is the limit doing its work: too much traffic, not a fault. "
                    "A 'cut' stream had got its status line, but perhaps no token yet.",
                    [
                        query(
                            f"sum by (outcome) ({rate('adaptiveserve_requests_total', SERVED + NOT_OK)})",
                            "{{outcome}}",
                        ),
                        query(
                            "sum("
                            + rate("adaptiveserve_streams_cut_total", 'outcome!~"client_cancelled|cancelled"')
                            + ")",
                            "cut mid-stream",
                        ),
                    ],
                    unit="reqps",
                    axisSoftMax=1,
                    styles=(
                        style("rejected", color=REJECTED),
                        style("cut mid-stream", color=FAILED, lineStyle=DASHED),
                        HIDE_ALL_ZERO,
                    ),
                ),
            ),
        ],
    ),
    (1, [(24, row("Waiting: where do requests spend their time?"))]),
    (
        8,
        [
            (6, replica_load(REPLICAS[0], "a")),
            (6, replica_load(REPLICAS[1], "b")),
            (
                6,
                timeseries(
                    "5 Where first-token time goes",
                    "Of the mean time to first token, how much is vLLM's queue, how much its prefill, and how much "
                    "the rest (gateway, network, tokenizer)? Without stream: true, the rest is mostly the time to "
                    "generate the whole answer. Only replicas that answer Prometheus are counted.",
                    "queue dominates: overload. Prefill: cache misses. The rest, for streams: not the GPU.",
                    [
                        query(QUEUE, "queue"),
                        query(PREFILL, "prefill"),
                        query(f"clamp_min({mean_where_vllm_answers(TTFB)} - {QUEUE} - {PREFILL}, 0)", "the rest"),
                    ],
                    unit="s",
                    stack=True,
                    styles=(
                        style("queue", color=LATE),
                        style("prefill", color=IN_TIME),
                        style("the rest", color=NEUTRAL),
                    ),
                ),
            ),
            (
                6,
                timeseries(
                    "6 Time between tokens",
                    "How fast do started streams run? Solid: mean, against the 40 ms objective. Dashed: p99.",
                    "one replica slower than the other while panel 2 looks fine. Health checks cannot see that.",
                    [
                        per_replica(mean("vllm:inter_token_latency_seconds", "worker")),
                        per_replica(
                            "histogram_quantile(0.99, sum by (worker, le) ("
                            + rate("vllm:inter_token_latency_seconds_bucket")
                            + "))",
                            " p99",
                        ),
                    ],
                    unit="s",
                    line=0.04,
                    styles=(*REPLICA_STYLES, style("p99$", regex=True, lineStyle=DASHED, lineWidth=1)),
                ),
            ),
        ],
    ),
    (1, [(24, row("Routing: why does traffic go where it goes, and does it pay off?"))]),
    (5, [(24, replica_table())]),
    (
        8,
        [
            (
                6,
                timeseries(
                    "8 Cache hits: predicted and counted",
                    "Does the gateway know what each replica has cached? Solid: what vLLM counted. "
                    "Dashed: what the gateway predicted.",
                    "a gap above 5 points. Routing then follows a wrong map.",
                    [
                        per_replica(cache_share("vllm:prefix_cache_hits_total", "vllm:prefix_cache_queries_total")),
                        per_replica(
                            cache_share("adaptiveserve_matched_bytes_total", "adaptiveserve_prompt_bytes_total"),
                            " predicted",
                        ),
                    ],
                    unit="percentunit",
                    styles=(*REPLICA_STYLES, style("predicted$", regex=True, lineStyle=DASHED)),
                ),
            ),
            (
                6,
                timeseries(
                    "9 Why each replica was chosen",
                    "Does the policy weigh load, or only follow the cache? Dashed: prompts the index could not read, "
                    "such as chat. 'spill' and 'retry' are the gateway's: the chosen replica was full, or it failed. "
                    "Round robin and least-request have no other reasons.",
                    "no 'load' at all while one replica is full.",
                    [
                        query(f"sum by (reason) ({rate('adaptiveserve_route_reasons_total')})", "{{reason}}"),
                        query(f"sum({rate('adaptiveserve_unreadable_prompts_total')})", "unreadable prompt"),
                    ],
                    unit="reqps",
                    stack=True,
                    styles=(
                        style("affinity", color=IN_TIME),
                        style("load", color=LATE),
                        style("no_match", color=NEUTRAL),
                        style("spill", color=REJECTED),
                        style("retry", color=FAILED),
                        style(
                            "unreadable prompt",
                            color=FAILED,
                            stacking={"mode": "none"},
                            fillOpacity=0,
                            lineWidth=2,
                            lineStyle=DASHED,
                        ),
                    ),
                ),
            ),
            (
                6,
                timeseries(
                    "10 First token by reason",
                    "What did a request get for the choice made? This is not proof of cause: 'load' is given exactly "
                    "when the system is busy, so those requests are slow for that reason too.",
                    "'affinity' slower than 'no_match'. The cache is then not worth the wait.",
                    [query(mean(TTFB, "reason"), "{{reason}}")],
                    unit="s",
                    showPoints="auto",
                    styles=(
                        style("affinity", color=IN_TIME),
                        style("load", color=LATE),
                        style("no_match", color=NEUTRAL),
                        style("spill", color=REJECTED),
                        style("retry", color=FAILED),
                    ),
                ),
            ),
            (
                6,
                timeseries(
                    "11 Attempts per replica",
                    "How is traffic split, and does a failing replica still get some? Dashed: attempts that failed. "
                    "Dotted: those sent to the other replica instead, by the replica that failed.",
                    "a failing replica that gets more traffic. It looks idle, so load-based policies prefer it.",
                    [
                        per_replica(f"sum by (worker) ({rate('adaptiveserve_attempts_total')})"),
                        per_replica(
                            "sum by (worker) ("
                            + rate("adaptiveserve_attempts_total", f'outcome!~"ok|{CLIENTS_DOING}"')
                            + ")",
                            " failed",
                        ),
                        query(
                            f"sum by (first_worker) ({rate('adaptiveserve_retries_total')})",
                            "{{first_worker}} retried",
                        ),
                    ],
                    unit="reqps",
                    styles=(
                        *REPLICA_STYLES,
                        style("failed$", regex=True, lineStyle=DASHED),
                        style("retried$", regex=True, lineStyle=DOTTED),
                    ),
                ),
            ),
        ],
    ),
    (1, [(24, row("Gateway and telemetry: can I trust what I see?"))]),
    (
        7,
        [
            (
                8,
                timeseries(
                    "12 Gateway CPU",
                    "Is the gateway itself the limit? It is one process on one core. Dashed: 70%.",
                    "near 70%.",
                    [query(rate("process_cpu_seconds_total", 'job="gateway"'), "gateway")],
                    unit="percentunit",
                    line=0.7,
                    styles=(style("gateway", color=IN_TIME),),
                ),
            ),
            (8, targets_up()),
            (
                8,
                timeseries(
                    "13b Scrape time",
                    "How long did each target take to answer Prometheus? The gateway answers on the event loop that "
                    "relays every stream.",
                    "the gateway's rises. Its event loop is stalled, and so is every stream.",
                    [
                        query('scrape_duration_seconds{job="gateway"}', "gateway"),
                        query('scrape_duration_seconds{job="vllm"}', "{{worker}}"),
                    ],
                    unit="s",
                    styles=(style("gateway", color=IN_TIME), *REPLICA_STYLES),
                ),
            ),
        ],
    ),
]


# --- the page


def annotation(name: str, expr: str, text: str, color: str) -> Json:
    return {
        "name": name,
        "datasource": SOURCE,
        "enable": True,
        "expr": expr,
        "step": "5s",
        "titleFormat": name,
        "textFormat": text,
        "iconColor": color,
    }


# Built on counters and start times, not on the current state: a replica that
# goes down and comes back between two scrapes would otherwise leave no trace.
ANNOTATIONS = [
    annotation(
        "replica changed health", "changes(adaptiveserve_worker_transitions_total[10s]) > 0", "{{worker}}", FAILED
    ),
    annotation(
        "gateway started",
        '(time() - process_start_time_seconds{job="gateway"} < 10)'
        " * on (instance) group_left (policy) adaptiveserve_info",
        "policy {{policy}}",
        IN_TIME,
    ),
    # A real vLLM answers only minutes after its process started, once the model
    # is loaded; the mock can restart between two scrapes. So: either sign.
    annotation(
        "replica started",
        'time() - process_start_time_seconds{job="vllm"} < 10'
        ' or (up{job="vllm"} == 1 unless up{job="vllm"} offset 5s == 1)',
        "{{worker}}",
        NEUTRAL,
    ),
    # In this order: the value is that of the left side, and Grafana draws no mark for a 0.
    annotation("target stopped answering", "up offset 5s == 1 and up == 0", "{{job}} {{worker}}", LATE),
]


def concrete(expr: str) -> str:
    """The query as Grafana sends it on a short time range: $__rate_interval is
    4 times the scrape interval."""
    return expr.replace(RATE, f"{4 * SCRAPE_SECONDS}s")


def build() -> Json:
    panels, y = [], 0
    for height, line in LAYOUT:
        x = 0
        for width, panel in line:
            targets = [{"refId": chr(ord("A") + n), "datasource": SOURCE, **t} for n, t in enumerate(panel["targets"])]
            grid = {"x": x, "y": y, "w": width, "h": height}
            panels.append({"id": len(panels) + 1, "datasource": SOURCE, "gridPos": grid, **panel, "targets": targets})
            x += width
        y += height
    return {
        "uid": "adaptiveserve",
        "title": "AdaptiveServe",
        "schemaVersion": 41,
        "editable": True,
        "graphTooltip": 1,  # one crosshair across all panels
        "time": {"from": "now-15m", "to": "now"},
        "refresh": "5s",
        "annotations": {"list": ANNOTATIONS},
        "panels": panels,
    }


def text() -> str:
    return json.dumps(build(), indent=1) + "\n"


if __name__ == "__main__":
    OUT.write_text(text())
    print(f"wrote {OUT}")
