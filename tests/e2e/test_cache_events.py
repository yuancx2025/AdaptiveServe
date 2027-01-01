"""The gateway listening to the cache events of mock engines, over real sockets.

Each listener test ends the same way: the index holds exactly the blocks that
the mock's cache holds. The event loops of the gateway and the mocks run in
other threads, so that is compared only once nothing changes any more.
"""

from __future__ import annotations

import logging
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from gateway import __main__ as gateway_main
from gateway.app import build_app
from gateway.cacheview import CacheView
from gateway.health import HealthMonitor
from gateway.kvevents import Endpoint, EventFeed, Timing
from gateway.kvindex import BLOCK_BYTES
from gateway.metrics import Metrics
from gateway.observed import ObservedIndex, load_token_bytes
from gateway.proxy import Config, Proxy, Worker
from gateway.registry import Registry
from gateway.router import Router
from mockworker import Config as MockConfig
from mockworker import Server as MockServer
from tests.conftest import running, wait_for
from tests.unit.test_metrics import Scrape

TOKENS = load_token_bytes("mockworker/tokenizer.json")
FAST = Timing(quiet=0.15, answer=0.5, silence=0.5, retry=0.1, startup=2.0)


class Engine:
    """A mock at one address whose engine process can be replaced."""

    def __init__(self, name: str, directory: str, blocks: int, buffer: int) -> None:
        self.name = name
        self.endpoint = Endpoint(f"ipc://{directory}/{name}.pub", f"ipc://{directory}/{name}.rep")
        self.cfg = MockConfig(
            ttft=0.005,
            itl=0.001,
            cache_blocks=blocks,
            kv_events=self.endpoint.events,
            kv_events_replay=self.endpoint.replay,
            kv_events_buffer=buffer,
        )
        self.url = ""
        self.start()

    def start(self) -> None:
        self.mock = MockServer(self.cfg)
        self.mock.start()

    def stop(self) -> None:
        """Ends its events. HTTP requests are still answered, so that the
        gateway keeps routing here."""
        self.mock.close()
        self.mock = MockServer(replace(self.cfg, kv_events="", kv_events_replay=""))

    async def __call__(self, scope, receive, send) -> None:
        await self.mock(scope, receive, send)

    def ask(self, letters: str, **body: object) -> None:
        """A request straight to the engine, past the gateway."""
        assert post(self.url, letters, **body).status_code == 200

    def faults(self, **faults: int) -> None:
        r = httpx.post(self.url + "/mock/kv-events", json=faults, trust_env=False)
        assert r.status_code == 200


@pytest.fixture
def engines(serve) -> Iterator:
    """engines("a", "b", blocks=...) -> the engines by name."""
    # Not tmp_path: the path of a socket can have only about 100 bytes.
    with tempfile.TemporaryDirectory(prefix="kv", dir="/tmp") as directory, ExitStack() as stack:

        def make(*names: str, blocks: int = 40, buffer: int = 10_000) -> dict[str, Engine]:
            made = {n: Engine(n, directory, blocks, buffer) for n in names}
            for e in made.values():
                stack.callback(lambda e=e: e.stop())
                e.url = stack.enter_context(running(e, lifespan="off"))
            return made

        yield make


class Gateway:
    def __init__(self, up: dict[str, Engine], view: str, shadows: tuple[str, ...], policy: str, timing: Timing) -> None:
        registry = Registry([Worker(i, httpx.URL(e.url)) for i, e in up.items()])
        self.index = ObservedIndex(up, TOKENS)
        self.feed = EventFeed(self.index, {i: e.endpoint for i, e in up.items()}, timing)
        routing, *others = (self._view(name, up) for name in (view, *shadows))
        self.router = Router(registry, policy, routing, shadows=others)
        monitor = HealthMonitor(registry, interval=0.05, timeout=0.5)
        metrics = Metrics(self.router)
        proxy = Proxy(Config(), self.router, metrics.hooks())
        self.app = build_app(proxy, self.router, monitor, metrics, self.feed)
        self.url = ""

    def _view(self, name: str, up: dict[str, Engine]) -> CacheView:
        feed, speculation = name.split("/")
        return CacheView(up, speculation, 40 * BLOCK_BYTES, self.index if feed == "events" else None)

    def workers(self) -> dict[str, dict]:
        return {w["id"]: w for w in httpx.get(self.url + "/debug/workers", trust_env=False).json()["workers"]}

    def feed_of(self, worker: str) -> dict:
        return self.workers()[worker]["feed"]

    def holds_what(self, engine: Engine) -> bool:
        """The index of that worker is trusted and equal to the engine's cache."""
        known = set(self.index._workers[engine.name].blocks)
        return self.feed_of(engine.name)["trusted"] and known == engine.mock.cache.keys()


@pytest.fixture
def gateway(serve):
    def make(
        up: dict[str, Engine],
        view: str = "events/in-flight",
        *shadows: str,
        policy: str = "prefix-aware",
        timing: Timing = FAST,
    ) -> Gateway:
        gw = Gateway(up, view, shadows, policy, timing)
        gw.url = serve(gw.app)
        return gw

    return make


def post(url: str, letters: str, headers: dict[str, str] | None = None, **body: object) -> httpx.Response:
    """A completion whose prompt is one full index block per letter."""
    prompt = "".join(x * BLOCK_BYTES for x in letters) + "?"
    r = httpx.post(
        url + "/v1/completions",
        json={"prompt": prompt, "max_tokens": 1} | body,
        headers=headers or {},
        trust_env=False,
        timeout=10,
    )
    return r


def test_follows_stores_and_evictions(engines, gateway) -> None:
    up = engines("a", blocks=12)
    gw = gateway(up)
    for letters in ("pqrs", "pqxy", "abcdef", "pq", "ghijkl"):
        assert post(gw.url, letters).status_code == 200
    wait_for(lambda: gw.holds_what(up["a"]))
    feed = gw.feed_of("a")
    assert feed["blocks"] == 12 and feed["complete"] and feed["generation"] == 0


def test_metrics_say_what_the_routing_view_matched(engines, gateway) -> None:
    """Here the engine reported the prompt. The gateway never sent it, so the shadow view does not know it."""
    up = engines("a", "b")
    up["b"].ask("abcdef")
    gw = gateway(up, "events/in-flight", "none/lru")
    assert post(gw.url, "abcdef").status_code == 200
    wait_for(lambda: gw.workers()["b"]["outcomes"] == {"ok": 1})
    assert gw.workers()["b"]["shadow"]["none/lru"]["matched_bytes"] == 0
    got = Scrape(httpx.get(gw.url + "/metrics", trust_env=False).content)
    assert got.by("adaptiveserve_matched_bytes_total", "worker") == {("b",): 6 * BLOCK_BYTES}
    assert got.by("adaptiveserve_route_reasons_total", "worker", "reason") == {("b", "affinity"): 1}
    assert got.total("adaptiveserve_ledger_corrections_total") == 0


# --- One test per row of the listener table in docs/plans/kv-events.md


def test_a_gateway_that_starts_late_learns_what_was_cached_before(engines, gateway) -> None:
    up = engines("a")
    for letters in ("pppp", "pppq", "abcd"):
        up["a"].ask(letters)
    gw = gateway(up)
    assert gw.holds_what(up["a"]), "start() waits for the first replay"
    assert post(gw.url, "ppppz").status_code == 200
    assert gw.workers()["a"]["prefix"]["reasons"] == {"affinity": 1}, "its very first request can follow the cache"


def test_lost_batches_are_fetched_when_the_next_one_arrives(engines, gateway) -> None:
    up = engines("a")
    gw = gateway(up, timing=Timing(quiet=30))  # so that only the gap can tell
    up["a"].faults(lose=2)
    for letters in ("abcd", "efgh", "ijkl"):
        up["a"].ask(letters)
    wait_for(lambda: gw.holds_what(up["a"]))
    assert gw.feed_of("a")["blocks"] == 12


def test_a_lost_last_batch_is_found_when_it_gets_quiet(engines, gateway) -> None:
    up = engines("a")
    gw = gateway(up)
    up["a"].ask("abcd")
    wait_for(lambda: gw.holds_what(up["a"]))
    up["a"].faults(lose=1)
    up["a"].ask("efgh")
    wait_for(lambda: gw.holds_what(up["a"]))


def test_batches_that_arrive_twice_or_late_change_nothing(engines, gateway) -> None:
    up = engines("a")
    gw = gateway(up)
    up["a"].faults(repeat=3)
    for letters in ("abcd", "abxy", "abcd", "efgh"):
        up["a"].ask(letters)
    wait_for(lambda: gw.holds_what(up["a"]))
    up["a"].faults(delay_ms=200)
    up["a"].ask("ijkl")
    wait_for(lambda: gw.holds_what(up["a"]))


@pytest.mark.parametrize("traffic", [False, True], ids=["idle", "busy"])
def test_a_restarted_engine_starts_a_new_generation(engines, gateway, caplog, traffic: bool) -> None:
    """Its batches are numbered from 0 again. The old connection stays silent,
    whatever the new process sends, so the listener has to ask."""
    up = engines("a")
    gw = gateway(up)
    for letters in ("abcd", "efgh", "ijkl"):
        up["a"].ask(letters)
    wait_for(lambda: gw.holds_what(up["a"]))
    up["a"].stop()
    up["a"].start()

    new_prompts = (f"{n:04d}" for n in range(1000))

    def noticed() -> bool:
        if traffic:
            up["a"].ask(next(new_prompts))
        return gw.feed_of("a")["generation"] == 1

    wait_for(noticed)
    wait_for(lambda: gw.holds_what(up["a"]))
    assert "engine restarted" in caplog.text


def test_a_reset_cache_empties_the_index_with_the_next_request(engines, gateway) -> None:
    up = engines("a")
    gw = gateway(up)
    up["a"].ask("abcd")
    wait_for(lambda: gw.holds_what(up["a"]))
    assert httpx.post(up["a"].url + "/reset_prefix_cache", trust_env=False).json() == {"success": True}
    up["a"].ask("wx")
    wait_for(lambda: gw.holds_what(up["a"]))
    assert (gw.feed_of("a")["blocks"], gw.feed_of("a")["generation"]) == (2, 0)


def test_history_the_engine_no_longer_has_leaves_the_index_incomplete(engines, gateway, caplog) -> None:
    """The buffer kept 3 batches. What was announced before them stays unknown,
    but nothing is claimed that is not cached."""
    up = engines("a", buffer=3)
    for letters in ("pppp", "abcd", "efgh", "ijkl", "ppppq"):
        up["a"].ask(letters)
    gw = gateway(up)
    feed = gw.feed_of("a")
    assert feed["trusted"] and not feed["complete"] and "index is incomplete" in caplog.text
    assert set(gw.index._workers["a"].blocks) < up["a"].mock.cache.keys()
    post(gw.url, "ppppz")
    assert gw.workers()["a"]["prefix"]["reasons"] == {"no_match": 1}, "the most used prefix is the oldest"


def test_a_silent_engine_is_no_longer_believed_until_it_answers(engines, gateway) -> None:
    up = engines("a")
    gw = gateway(up)
    post(gw.url, "pppp")
    wait_for(lambda: gw.holds_what(up["a"]))
    up["a"].stop()  # its events stop; its HTTP server still answers
    wait_for(lambda: not gw.feed_of("a")["trusted"], timeout=4)
    assert gw.feed_of("a")["blocks"] == 4, "kept, in case it is the same process that comes back"
    post(gw.url, "ppppz")
    assert gw.workers()["a"]["prefix"]["reasons"] == {"no_match": 2}
    up["a"].start()
    wait_for(lambda: gw.holds_what(up["a"]), timeout=4)


def test_a_restarted_gateway_catches_up(engines, gateway) -> None:
    up = engines("a", "b")
    first = gateway(up)
    for letters in ("pppp", "qqqq", "rrrr"):
        post(first.url, letters)
    second = gateway(up)
    assert all(second.holds_what(e) for e in up.values())
    where = {i for i, w in first.workers().items() if w["prefix"]["matched_bytes"] or w["feed"]["blocks"] == 8}
    assert where, "one of them got two of the prompts"


def test_the_command_line_leads_to_a_running_feed(engines, serve, monkeypatch) -> None:
    """From the flags to an index that follows the right worker."""
    up, apps = engines("a", "b"), []
    monkeypatch.setattr(gateway_main, "configure_logging", lambda component: None)
    monkeypatch.setattr(gateway_main.uvicorn, "run", lambda app, **kw: apps.append(app))
    args = ["--policy", "prefix-aware", "--index-feed", "events", "--index-tokenizer", "mockworker/tokenizer.json"]
    for i, e in up.items():
        args += ["--worker", f"{i}={e.url}", "--worker-events", f"{i}={e.endpoint.events},{e.endpoint.replay}"]
    monkeypatch.setattr(sys, "argv", ["gateway", *args])
    gateway_main.main()
    url = serve(apps[0])
    up["b"].ask("pppp")

    def feeds() -> dict[str, tuple[bool, int]]:
        workers = httpx.get(url + "/debug/workers", trust_env=False).json()["workers"]
        return {w["id"]: (w["feed"]["trusted"], w["feed"]["blocks"]) for w in workers}

    wait_for(lambda: feeds() == {"a": (True, 0), "b": (True, 4)})
    assert post(url, "ppppz").headers["x-worker-id"] == "b"


# --- Routing on events


def hold(stack: ExitStack, gw: Gateway, letters: str) -> str:
    """Opens a stream that stays in prefill. Leaving the stack cancels it."""
    client = stack.enter_context(httpx.Client(trust_env=False, timeout=10))
    body = {"prompt": "".join(x * BLOCK_BYTES for x in letters) + "?", "max_tokens": 1, "stream": True}
    r = stack.enter_context(
        client.stream("POST", gw.url + "/v1/completions", json=body, headers={"X-Mock-TTFT-Ms": "30000"})
    )
    assert r.status_code == 200
    return r.headers["x-worker-id"]


def test_a_burst_splits_on_events_alone_and_stays_together_with_speculation(engines, gateway) -> None:
    """Four requests with a new prefix, all sent before the first one's prefill
    ends and its blocks are announced."""
    up = engines("a", "b")
    for view, workers in (("events/none", {"a", "b"}), ("events/in-flight", {"a"})):
        gw = gateway(up, view)
        with ExitStack() as stack:
            assert {hold(stack, gw, "wxyz" if view == "events/none" else "stuv") for _ in range(4)} == workers


def test_an_eviction_ends_the_affinity_only_with_events(engines, gateway) -> None:
    """The worker evicts the prefix because of traffic this gateway never saw."""
    up = engines("a", "b", blocks=10)
    gw = gateway(up, "events/in-flight", "none/lru")
    assert post(gw.url, "pppp").headers["x-worker-id"] == "a"
    up["a"].ask("abcdefgh")
    wait_for(lambda: gw.holds_what(up["a"]))
    post(gw.url, "ppppz")
    a, b = gw.workers()["a"], gw.workers()["b"]
    assert a["prefix"]["reasons"] | b["prefix"]["reasons"] == {"no_match": 1}, "the prefix is gone and it knows"
    guessed = sum(w["shadow"]["none/lru"]["matched_bytes"] for w in (a, b))
    assert guessed in (0, 4 * BLOCK_BYTES)  # what the guess said about the worker that was chosen


def test_shadow_views_only_log(engines, gateway, caplog) -> None:
    """V0 routes. The log shows what V2 and V3 would have said and done."""
    up = engines("a", "b")
    up["b"].ask("pppp")  # b has the prefix, and only the events know
    caplog.set_level(logging.INFO, logger="gateway.proxy")
    gw = gateway(up, "none/lru", "events/none", "events/in-flight")
    assert post(gw.url, "ppppz").headers["x-worker-id"] == "a"
    wait_for(lambda: any(r.getMessage() == "request finished" for r in caplog.records))
    [log] = [r.fields for r in caplog.records if r.getMessage() == "request finished"]
    assert log["route_reason"] == "no_match"
    assert log["shadow"] == {
        "events/none": {"matched_bytes": 0, "worker": "b"},
        "events/in-flight": {"matched_bytes": 0, "worker": "b"},
    }


def test_a_late_release_leaves_the_new_process_alone(engines, gateway) -> None:
    """A request hangs on while its engine is replaced. When it ends, it must
    not take away what is assumed about the new one."""
    up = engines("a")
    gw = gateway(up)
    up["a"].ask("aa")  # something to recognize the old process by
    wait_for(lambda: gw.holds_what(up["a"]))

    def assumed() -> int:
        return gw.workers()["a"]["prefix"]["indexed_blocks"]

    with ExitStack() as new:
        with ExitStack() as old:
            hold(old, gw, "pppp")
            assert assumed() == 4
            up["a"].stop()
            up["a"].start()
            up["a"].ask("zz")
            wait_for(lambda: gw.feed_of("a")["generation"] == 1)
            assert assumed() == 0
            hold(new, gw, "pppp")
            assert assumed() == 4
        wait_for(lambda: gw.workers()["a"]["in_flight"] == 1)
        assert assumed() == 4
    wait_for(lambda: gw.workers()["a"]["in_flight"] == 0)
    assert assumed() == 0


def test_the_logs_never_show_a_prompt(engines, gateway, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    up = engines("a", "b")
    gw = gateway(up, "events/in-flight", "none/lru")
    for letters in ("wwww", "wwwz"):
        post(gw.url, letters)
    up["a"].stop()
    up["a"].start()
    wait_for(lambda: gw.feed_of("a")["generation"] == 1)
    shown = "\n".join(f"{r.getMessage()} {getattr(r, 'fields', '')}" for r in caplog.records)
    assert "wwww" not in shown and str([ord("w")] * 2)[1:-1] not in shown
    assert Path("mockworker/tokenizer.json").exists()
