from __future__ import annotations

import json
import time
from collections import Counter

import httpx
import pytest
from prometheus_client.parser import text_string_to_metric_families

from gateway.__main__ import parse_worker_id
from gateway.cacheview import SPECULATIONS, CacheView
from gateway.kvindex import BLOCK_BYTES
from gateway.metrics import Metrics
from gateway.proxy import Outcome, RequestState, StaticPicker, Worker
from gateway.registry import Registry
from gateway.router import NEEDS_INDEX, POLICIES, Router


class Scrape:
    """An answer of GET /metrics, read with Prometheus's own client library.
    That parser is lenient, so the rules it does not enforce are checked here."""

    def __init__(self, body: bytes) -> None:
        families = list(text_string_to_metric_families(body.decode()))
        self.types = {f.name: f.type for f in families}
        assert len(self.types) == len(families), "a metric's lines are not all together"
        for f in families:
            assert f.documentation and f.type != "unknown", f"{f.name} has no HELP or no TYPE"
        samples = [s for f in families for s in f.samples]
        self.samples = {(s.name, frozenset(s.labels.items())): s.value for s in samples}
        assert len(self.samples) == len(samples), "a series is exported twice"

    def total(self, name: str, **labels: str) -> float:
        """The sum of a metric's series that have these labels."""
        return sum(v for (n, have), v in self.samples.items() if n == name and labels.items() <= have)

    def by(self, name: str, *labels: str) -> dict[tuple[str, ...], float]:
        """A metric's sums by the values of these labels, without the zeros."""
        out: Counter[tuple[str, ...]] = Counter()
        for (n, have), value in self.samples.items():
            if n == name:
                out[tuple(dict(have)[label] for label in labels)] += value
        return {k: v for k, v in out.items() if v}

    def values(self, name: str, label: str) -> set[str]:
        """The values a label takes, on series at 0 too."""
        return {dict(have)[label] for n, have in self.samples if n == name}


def scrape(metrics: Metrics) -> Scrape:
    return Scrape(metrics.render())


def router(
    policy: str = "prefix-aware",
    index: bool = True,
    ids: tuple[str, ...] = ("a", "b"),
    speculation: str = "lru",
) -> Router:
    registry = Registry([Worker(i, httpx.URL(f"http://127.0.0.1:{8000 + n}")) for n, i in enumerate(ids)])
    for i in ids:
        registry.record_probe(i, True, "test")
    return Router(registry, policy, CacheView(ids, speculation, 100 * BLOCK_BYTES) if index else None)


def begin(
    picker: Router | StaticPicker,
    metrics: Metrics,
    prompt: str = "hi",
    *,
    path: str = "/v1/completions",
    request_id: str = "r",
    age: float = 0.0,
) -> RequestState:
    """What the proxy does with a request up to the worker_picked hook. It arrived `age` seconds ago."""
    rs = RequestState(id=request_id, method="POST", path=path, start=time.monotonic() - age)
    rs.selection = picker.pick({"path": path}, json.dumps({"prompt": prompt, "max_tokens": 10}).encode())
    assert rs.selection is not None
    rs.worker, rs.slot_held = rs.selection.worker, True
    metrics.hooks().worker_picked(rs)
    return rs


def end(picker: Router | StaticPicker, metrics: Metrics, rs: RequestState, outcome: Outcome, ttfb: float = 0.1) -> None:
    """What the proxy does when the request ends."""
    rs.first_byte_at, rs.outcome, rs.slot_held = rs.start + ttfb, outcome, False
    picker.release(rs)
    picker.record(rs)
    metrics.hooks().stream_end(rs)


# (policy, with a prefix index)
PICKERS = [("static", False), ("least-request", True), *((p, p in NEEDS_INDEX) for p in POLICIES)]


@pytest.mark.parametrize(("policy", "index"), PICKERS)
def test_every_series_is_there_before_the_first_request(policy: str, index: bool) -> None:
    """rate() misses the first event of a series that starts with it, so
    traffic may change values but never add a series."""
    picker = StaticPicker(Worker("a", httpx.URL("http://w"))) if policy == "static" else router(policy, index)
    metrics = Metrics(picker)
    before = scrape(metrics)
    for n, outcome in enumerate([*Outcome, *Outcome]):
        for path in ("/v1/completions", "/v1/chat/completions", "/v1/models"):
            end(picker, metrics, begin(picker, metrics, "p" * 2048 + str(n), path=path), outcome)
    after = scrape(metrics)
    assert after.samples.keys() == before.samples.keys()
    assert after.total("adaptiveserve_requests_total") == 6 * len(Outcome)

    # Any routed gateway can retry or spill. Only the policies that read the index give reasons of their own.
    gateways_own = set() if policy == "static" else {"retry", "spill"}
    reasons = {"affinity", "load", "no_match"} if policy in NEEDS_INDEX else set()
    assert before.values("adaptiveserve_ttfb_seconds_count", "reason") == (reasons or {"none"}) | gateways_own
    assert before.values("adaptiveserve_route_reasons_total", "reason") == (reasons | gateways_own if index else set())
    assert before.values("adaptiveserve_info", "policy") == {policy}


def test_a_static_gateway_exports_only_what_it_knows() -> None:
    types = scrape(Metrics(StaticPicker(Worker("worker-0", httpx.URL("http://w"))))).types
    assert types == {
        "adaptiveserve_requests": "counter",  # the parser drops _total
        "adaptiveserve_streams_cut": "counter",
        "adaptiveserve_ttfb_seconds": "histogram",
        "adaptiveserve_worker_overdue_requests": "gauge",
        "adaptiveserve_info": "gauge",
        "process_cpu_seconds": "counter",
        "process_start_time_seconds": "gauge",
    }


def test_worker_state_is_read_when_prometheus_asks() -> None:
    r = router("prefix-aware")
    metrics = Metrics(r)
    prompt = "p" * 2048  # 512 tokens at 4 bytes each
    end(r, metrics, begin(r, metrics, prompt), Outcome.OK)
    begin(r, metrics, prompt)  # still running on a, which has the prompt
    r.registry.record_probe("b", False, "test")
    r.registry.record_probe("b", False, "test")

    got = scrape(metrics)
    assert got.types["adaptiveserve_worker_up"] == got.types["adaptiveserve_worker_in_flight"] == "gauge"
    assert got.by("adaptiveserve_worker_up", "worker") == {("a",): 1}
    assert got.values("adaptiveserve_worker_up", "worker") == {"a", "b"}, "a worker that is down must show as 0"
    assert got.by("adaptiveserve_worker_transitions_total", "worker") == {("a",): 1, ("b",): 2}
    assert got.by("adaptiveserve_worker_in_flight", "worker") == {("a",): 1}
    assert got.by("adaptiveserve_worker_reserved_tokens", "worker", "kind") == {("a", "decode"): 10}  # all cached
    assert got.by("adaptiveserve_attempts_total", "worker", "outcome") == {("a", "ok"): 1}
    assert got.by("adaptiveserve_prompt_bytes_total", "worker") == {("a",): 4096}
    assert got.by("adaptiveserve_matched_bytes_total", "worker") == {("a",): 2048}
    assert got.by("adaptiveserve_route_reasons_total", "worker", "reason") == {
        ("a", "no_match"): 1,
        ("a", "affinity"): 1,
    }


@pytest.mark.parametrize("speculation", SPECULATIONS)
def test_matched_bytes_follow_what_the_index_assumes(speculation: str) -> None:
    """The same prompt while the first is still running, and again after both have ended."""
    r = router("prefix-aware", speculation=speculation)
    metrics = Metrics(r)
    prompt = "p" * 2048
    first = begin(r, metrics, prompt)
    end(r, metrics, begin(r, metrics, prompt), Outcome.OK)
    end(r, metrics, first, Outcome.OK)
    end(r, metrics, begin(r, metrics, prompt), Outcome.OK)

    matches = {"none": 0, "in-flight": 1, "lru": 2}[speculation]
    got = scrape(metrics)
    assert got.total("adaptiveserve_prompt_bytes_total") == 3 * len(prompt)
    assert got.total("adaptiveserve_matched_bytes_total") == matches * len(prompt)
    assert got.total("adaptiveserve_route_reasons_total", reason="affinity") == matches
    assert got.total("adaptiveserve_ledger_corrections_total") == 0


def test_the_limit_is_exported_and_0_means_none() -> None:
    r = router("cost-aware")
    assert scrape(Metrics(r)).by("adaptiveserve_worker_limit", "worker") == {}
    assert scrape(Metrics(r)).values("adaptiveserve_worker_limit", "worker") == {"a", "b"}, "at 0, not missing"
    assert scrape(Metrics(r)).values("adaptiveserve_info", "max_in_flight") == {"none"}
    limited = Metrics(Router(r.registry, "cost-aware", r.index, max_in_flight=18))
    assert scrape(limited).by("adaptiveserve_worker_limit", "worker") == {("a",): 18, ("b",): 18}
    assert scrape(limited).values("adaptiveserve_info", "max_in_flight") == {"18"}


def test_retries_are_counted_by_the_worker_that_failed() -> None:
    r = router("round-robin", index=False)
    metrics = Metrics(r)
    rs = begin(r, metrics)  # a, which fails
    r.release(rs)
    r.record(rs, Outcome.UPSTREAM_ERROR)
    rs.first_worker = rs.worker
    rs.selection = r.pick({"path": rs.path}, b"{}", exclude=("a",))
    rs.worker = rs.selection.worker
    metrics.hooks().worker_picked(rs)
    end(r, metrics, rs, Outcome.OK)
    got = scrape(metrics)
    assert got.by("adaptiveserve_retries_total", "first_worker") == {("a",): 1}
    assert got.values("adaptiveserve_retries_total", "first_worker") == {"a", "b"}
    assert got.total("adaptiveserve_requests_total") == 1 and got.total("adaptiveserve_attempts_total") == 2


def test_first_byte_times_fall_in_the_bucket_that_ends_with_them() -> None:
    """Exactly 1 s is in time: the objective is a bucket bound, and bounds are inclusive."""
    picker = StaticPicker(Worker("a", httpx.URL("http://w")))
    metrics = Metrics(picker)
    for ttfb in (0.01, 1.0, 1.25, 100.0):
        rs = begin(picker, metrics)
        rs.start = 0.0  # so that start + ttfb is exact
        end(picker, metrics, rs, Outcome.OK, ttfb)
    got = scrape(metrics)
    want = {"0.025": 1, "0.75": 1, "1.0": 2, "1.5": 3, "60.0": 3, "+Inf": 4}
    assert {le: got.total("adaptiveserve_ttfb_seconds_bucket", le=le) for le in want} == want
    assert got.by("adaptiveserve_ttfb_seconds_count", "worker", "reason") == {("a", "none"): 4}
    assert got.total("adaptiveserve_ttfb_seconds_sum") == pytest.approx(102.26)


def test_first_byte_times_cover_only_answered_completions_and_chat() -> None:
    r = router("prefix-aware")
    metrics = Metrics(r)
    for path in ("/v1/completions", "/v1/chat/completions", "/v1/models"):
        for outcome in (Outcome.OK, Outcome.UPSTREAM_ERROR):
            end(r, metrics, begin(r, metrics, path=path), outcome)
    got = scrape(metrics)
    assert got.total("adaptiveserve_ttfb_seconds_count") == 2
    assert got.by("adaptiveserve_requests_total", "endpoint", "outcome") == {
        (endpoint, outcome): 1 for endpoint in ("completions", "chat", "other") for outcome in ("ok", "upstream_error")
    }


def test_an_invented_path_is_not_a_new_series() -> None:
    r = router()
    metrics = Metrics(r)
    for n in range(3):
        end(r, metrics, begin(r, metrics, path=f"/v1/invented-{n}"), Outcome.UPSTREAM_4XX)
    assert b"invented" not in metrics.render()
    assert scrape(metrics).by("adaptiveserve_requests_total", "endpoint", "outcome") == {("other", "upstream_4xx"): 3}


def test_worker_ids_survive_quotes_and_backslashes() -> None:
    odd = parse_worker_id('gpu"\\n"\\')  # the CLI accepts it; the last backslash would escape the closing quote
    r = router(ids=(odd, "b"))
    metrics = Metrics(r)
    end(r, metrics, begin(r, metrics), Outcome.OK)
    got = scrape(metrics)
    assert got.by("adaptiveserve_attempts_total", "worker", "outcome") == {(odd, "ok"): 1}
    assert {dict(labels)["worker"] for _, labels in got.samples if "worker" in dict(labels)} == {odd, "b"}


def test_overdue_requests_wait_at_a_worker_without_a_first_byte() -> None:
    r = router("round-robin", index=False)
    metrics = Metrics(r)
    begin(r, metrics)  # a, just arrived
    answering = begin(r, metrics, age=5)  # b, already sending
    answering.first_byte_at = time.monotonic()
    given_up = begin(r, metrics, age=5)  # a, but the gateway has released it and is telling the client
    given_up.slot_held = False
    assert scrape(metrics).by("adaptiveserve_worker_overdue_requests", "worker") == {}
    overdue = begin(r, metrics, age=5)  # b
    assert scrape(metrics).by("adaptiveserve_worker_overdue_requests", "worker") == {("b",): 1}
    end(r, metrics, overdue, Outcome.UPSTREAM_IDLE)
    got = scrape(metrics)
    assert got.by("adaptiveserve_worker_overdue_requests", "worker") == {}
    assert got.values("adaptiveserve_worker_overdue_requests", "worker") == {"a", "b"}


def test_open_requests_with_the_same_id_are_counted_apart() -> None:
    """A client chooses X-Request-ID, so it can repeat."""
    r = router("least-request", index=False)
    metrics = Metrics(r)
    first, second = (begin(r, metrics, request_id="same", age=5) for _ in range(2))
    assert scrape(metrics).total("adaptiveserve_worker_overdue_requests") == 2
    end(r, metrics, first, Outcome.OK)
    assert scrape(metrics).by("adaptiveserve_worker_overdue_requests", "worker") == {("b",): 1}
    end(r, metrics, second, Outcome.OK)
    assert scrape(metrics).total("adaptiveserve_requests_total") == 2


@pytest.mark.parametrize(("index", "want"), [(True, 1), (False, 0)])
def test_unreadable_prompts_are_counted(index: bool, want: int) -> None:
    r = router("least-request", index)
    metrics = Metrics(r)
    begin(r, metrics, path="/v1/completions")
    begin(r, metrics, path="/v1/models")  # has no prompt to read
    assert scrape(metrics).total("adaptiveserve_unreadable_prompts_total") == 0
    begin(r, metrics, path="/v1/chat/completions")
    assert scrape(metrics).total("adaptiveserve_unreadable_prompts_total") == want


def test_ledger_corrections_are_exported() -> None:
    r = router()
    metrics = Metrics(r)
    end(r, metrics, begin(r, metrics), Outcome.OK)
    assert scrape(metrics).samples["adaptiveserve_ledger_corrections_total", frozenset()] == 0
    r.registry.release("a")
    assert scrape(metrics).samples["adaptiveserve_ledger_corrections_total", frozenset()] == 1


def test_process_metrics() -> None:
    created, cpu = time.time(), time.process_time()
    metrics = Metrics(router())
    started = time.time()
    while time.process_time() < cpu + 0.02:
        pass
    got = scrape(metrics)
    assert cpu + 0.02 <= got.total("process_cpu_seconds_total") <= time.process_time()
    # Not the time of the scrape: the dashboard would mark a restart every 5 seconds.
    assert created <= got.total("process_start_time_seconds") <= started
