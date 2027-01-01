"""The Grafana dashboard against what the gateway, the mock and real vLLM export.

A dashboard breaks silently: a renamed metric is an empty panel, not an error.
These tests need no running stack. `make observe-check` asks a real Prometheus,
and `make observe-test` runs the queries on made-up series with known answers.
"""

from __future__ import annotations

import re
import runpy
from pathlib import Path

import httpx
import pytest
from prometheus_client.parser import text_string_to_metric_families

from gateway.cacheview import CacheView
from gateway.metrics import TTFB_SLO, Metrics
from gateway.proxy import Outcome, Worker
from gateway.registry import Registry
from gateway.router import Reason, Router
from mockworker import Config as MockConfig
from mockworker import Server as MockServer

ROOT = Path(__file__).parents[2]
COMPOSE = ROOT / "deploy/compose"
SOURCE = runpy.run_path(str(COMPOSE / "grafana/dashboard.py"))
DASHBOARD = SOURCE["build"]()
PANELS = [p for p in DASHBOARD["panels"] if p["type"] != "row"]
QUERIES = [(p["title"], t["expr"]) for p in PANELS for t in p["targets"]]
QUERIES += [(a["name"], a["expr"]) for a in DASHBOARD["annotations"]["list"]]
REAL_VLLM = ROOT / "experiments/raw/w4-main-principal/vllm-metrics-end-a.txt"

METRIC = re.compile(r"\b((?:adaptiveserve_|vllm:|process_)[a-z_:]+|up|scrape_duration_seconds)\b(?:\{([^}]*)\})?")
MATCHER = re.compile(r'(\w+)(=~|!~|!=|=)"([^"]*)"')
# Prometheus adds these to every sample: job and instance itself, worker from
# the static label of each vLLM target.
FROM_SCRAPE = {"job", "instance", "worker"}


def exported(text: str) -> dict[str, set[str]]:
    """Every sample name in a scrape, with its label names."""
    names: dict[str, set[str]] = {}
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            names.setdefault(sample.name, set()).update(sample.labels)
    return names


def gateway_metrics() -> dict[str, set[str]]:
    registry = Registry([Worker("replica-a", httpx.URL("http://a")), Worker("replica-b", httpx.URL("http://b"))])
    router = Router(registry, "cost-aware", CacheView(["replica-a", "replica-b"], "lru", 1 << 20))
    return exported(Metrics(router).render().decode())


def uses(prefix: str) -> list[tuple[str, str, set[str]]]:
    """(panel, metric, label names it is filtered by) for every use of a metric."""
    found = []
    for title, expr in QUERIES:
        for name, labels in METRIC.findall(expr):
            if name.startswith(prefix):
                found.append((title, name, {label for label, _, _ in MATCHER.findall(labels)}))
    assert found
    return found


def test_the_json_is_what_the_source_writes() -> None:
    assert SOURCE["OUT"].read_text() == SOURCE["text"](), "run `make dashboard`"


def test_every_gateway_metric_exists() -> None:
    have = gateway_metrics()
    for title, name, labels in uses("adaptiveserve_") + uses("process_"):
        assert name in have, f"{title}: the gateway does not export {name}"
        assert labels <= have[name] | FROM_SCRAPE, f"{title}: {name} has no labels {labels - have[name]}"


@pytest.mark.parametrize("source", ["the mock", "real vLLM 0.34.0"])
def test_every_vllm_metric_exists(source: str) -> None:
    mock = MockServer(MockConfig(max_running=16))
    have = exported(mock._metrics() if source == "the mock" else REAL_VLLM.read_text())
    for title, name, labels in uses("vllm:") + [("restart annotation", "process_start_time_seconds", set())]:
        assert name in have, f"{title}: {source} does not export {name}"
        assert labels <= have[name] | FROM_SCRAPE, f"{title}: {name} has no labels {labels - have[name]}"


def test_label_values_in_filters_exist() -> None:
    """A typo in outcome!~"..." matches everything and is never noticed."""
    known = {
        "outcome": {str(o) for o in Outcome} | {"unset"},
        "reason": {str(r) for r in Reason} | {"none"},
        "endpoint": {"completions", "chat", "other"},
        "worker": set(SOURCE["REPLICAS"]),
        "job": {"gateway", "vllm"},
        "le": {str(TTFB_SLO)},
    }
    for title, expr in QUERIES:
        for _, labels in METRIC.findall(expr):
            for label, _, value in MATCHER.findall(labels):
                assert set(value.split("|")) <= known[label], f"{title}: {label} {value!r}"


def test_the_replicas_have_the_same_names_everywhere() -> None:
    """The label `worker` is the only link between the gateway's view of a
    replica and vLLM's. A mismatch empties panels without an error."""
    compose = (ROOT / "deploy/compose/compose.yaml").read_text()
    scrape = (ROOT / "deploy/compose/prometheus/prometheus.yml").read_text()
    slurm = (ROOT / "deploy/slurm/common.sh").read_text()
    for replica in SOURCE["REPLICAS"]:
        assert f'"{replica}=http://{replica}:8000"' in compose
        assert f"targets: [{replica}:8000]\n        labels: {{worker: {replica}}}" in scrape
        assert f"labels: {{worker: {replica}}}" in slurm and f'--worker {replica}="$' in slurm


def test_settings_that_must_agree_do() -> None:
    """Each pair lives in two files that cannot read each other."""
    scrape = re.search(r"scrape_interval: (\d+)s", (COMPOSE / "prometheus/prometheus.yml").read_text())[1]
    source = (COMPOSE / "grafana/provisioning/datasources/prometheus.yml").read_text()
    assert f"timeInterval: {scrape}s" in source and int(scrape) == SOURCE["SCRAPE_SECONDS"]
    slots = re.findall(r'--max-running, "(\d+)"', (COMPOSE / "compose.yaml").read_text())
    assert slots == [str(SOURCE["SLOTS"])] * len(SOURCE["REPLICAS"])


def test_the_runbook_describes_every_drill_and_outcome() -> None:
    runbook = (ROOT / "docs/runbook.md").read_text()
    for name in [*runpy.run_path(str(COMPOSE / "drill.py"))["FAULTS"], *Outcome]:
        assert f"`{name}`" in runbook, name


def test_missing_data_never_looks_like_zero() -> None:
    for title, expr in QUERIES:
        assert "vector(0)" not in expr, title
    for p in PANELS:
        if p["type"] == "timeseries":
            assert p["fieldConfig"]["defaults"]["custom"]["spanNulls"] is False, p["title"]
        if p["type"] in ("stat", "table"):
            assert all(t["instant"] and not t["range"] for t in p["targets"]), f"{p['title']} outlives its data"
            # 0 / 0 without traffic is NaN, which would get the color of a good or a bad value.
            assert p["fieldConfig"]["defaults"]["mappings"][0]["options"]["match"] == "null+nan", p["title"]


def test_counters_are_read_as_rates() -> None:
    """A counter's value falls to 0 when the gateway restarts; its rate does
    not. "Bugs seen" is the exception: it shows the count since the start."""
    for title, expr in QUERIES:
        if title == "Bugs seen":
            continue
        for m in re.finditer(r"[a-z_:]+_(?:total|bucket|sum|count)\b", expr):
            before = expr[: m.start()]
            assert before.endswith(("rate(", "changes(")), f"{title}: {m[0]} without rate()"


def test_every_panel_says_what_trouble_looks_like() -> None:
    for p in PANELS:
        assert "?" in p["description"] or p["title"] == "Bugs seen", p["title"]
        assert "Trouble:" in p["description"], p["title"]


def test_every_style_applies_to_a_series() -> None:
    """Grafana ignores a style whose name or pattern matches nothing, and the
    series then gets a color that means something else."""
    names = {
        "worker": SOURCE["REPLICAS"],
        "first_worker": SOURCE["REPLICAS"],
        "reason": [str(r) for r in Reason],
        "outcome": [str(o) for o in Outcome],
    }
    for p in PANELS:
        if p["type"] != "timeseries":
            continue
        shown = set()
        for t in p["targets"]:
            label = re.search(r"\{\{(\w+)\}\}", t["legendFormat"])
            values = names[label[1]] if label else [""]
            shown |= {t["legendFormat"].replace(label[0] if label else "", v) for v in values}
        for o in p["fieldConfig"]["overrides"]:
            kind, want = o["matcher"]["id"], o["matcher"]["options"]
            if kind == "byName":
                assert want in shown, f"{p['title']}: no series is called {want!r}"
            elif kind == "byRegexp":
                # As Grafana reads it: /pattern/ is searched for, anything else must be the whole name.
                pattern = want.strip("/") if want.startswith("/") else f"^{want}$"
                hits = {name for name in shown if re.search(pattern, name)}
                assert hits, f"{p['title']}: {want} matches none of {shown}"
                if want.startswith("/^replica-a"):
                    assert hits == {n for n in shown if n.startswith("replica-a")}, p["title"]
