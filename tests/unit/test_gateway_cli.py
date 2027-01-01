from __future__ import annotations

import json
import logging
import sys

import pytest

import gateway.__main__ as gateway_main
from gateway.__main__ import main, parse_worker


@pytest.mark.parametrize("routed", [False, True])
@pytest.mark.parametrize("worker_id", ["", "a b", "snowman-☃", "a\tb", "a\nb"])
def test_invalid_worker_id_exits_before_listening(monkeypatch, capsys, routed, worker_id) -> None:
    url = "http://127.0.0.1:8000"
    args = ["--worker", f"{worker_id}={url}"] if routed else ["--worker-id", worker_id, "--upstream", url]
    monkeypatch.setattr(sys, "argv", ["gateway", *args])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "worker ID" in capsys.readouterr().err


@pytest.mark.parametrize("routed", [False, True])
@pytest.mark.parametrize(
    "url",
    [
        "http://dummy:example-secret@127.0.0.1:8000/path",
        "http://@127.0.0.1:8000",
        "http://127.0.0.1:8000/?",
        "http://127.0.0.1:8000/?q=1",
        "http://127.0.0.1:8000/#",
        "http://127.0.0.1:8000/#fragment",
        "ftp://127.0.0.1:8000/path",
        "http:///path",
        "http://[::1",
    ],
)
def test_invalid_base_url_exits_without_echoing_credentials(monkeypatch, capsys, routed, url) -> None:
    args = ["--worker", f"replica-a={url}"] if routed else ["--upstream", url]
    monkeypatch.setattr(sys, "argv", ["gateway", *args])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "worker base URL" in error
    assert "example-secret" not in error


def test_worker_base_path_is_preserved() -> None:
    worker = parse_worker("replica-a=https://[::1]:8000/engine%20path/")
    assert worker.id == "replica-a"
    assert worker.url.raw_path == b"/engine%20path/"


@pytest.mark.parametrize(
    ("args", "problem"),
    [
        (["--worker", "a=http://127.0.0.1:1", "--policy", "prefix-aware"], "needs --prefix-index-bytes"),
        (["--worker", "a=http://127.0.0.1:1", "--prefix-index-bytes", "10"], "capacity must be at least"),
        (["--upstream", "http://127.0.0.1:1", "--prefix-index-bytes", "4096"], "needs --worker"),
        (["--prefix-index-bytes", "4096"], "needs --worker"),
        (["--worker", "a=http://127.0.0.1:1", "--affinity-load-gap", "0"], "must be at least 1"),
        (["--index-speculation", "in-flight"], "--index-speculation needs --worker"),
        (["--worker", "a=http://127.0.0.1:1", "--index-speculation", "lru"], "lru needs --prefix-index-bytes"),
        (
            ["--worker", "a=http://127.0.0.1:1", "--index-speculation", "in-flight", "--prefix-index-bytes", "4096"],
            "no effect with --index-speculation in-flight",
        ),
        (["--worker", "a=http://127.0.0.1:1", "--index-speculation", "ttl"], "invalid choice"),
        (
            ["--worker", "a=http://127.0.0.1:1", "--prefix-index-bytes", "4096", "--benchmark-route-diagnostics"],
            "exactly two indexed workers",
        ),
        (
            ["--worker", "a=http://127.0.0.1:1", "--worker", "b=http://127.0.0.1:2", "--benchmark-route-diagnostics"],
            "exactly two indexed workers",
        ),
        (["--worker", "a=http://127.0.0.1:1", "--max-in-flight", "-1"], "must not be negative"),
        (["--upstream", "http://127.0.0.1:1", "--max-in-flight", "18"], "needs --worker"),
        (["--worker", "a=http://127.0.0.1:1", "--retries", "2"], "invalid choice"),
    ],
)
def test_bad_routing_settings_exit_before_listening(monkeypatch, capsys, args, problem) -> None:
    monkeypatch.setattr(sys, "argv", ["gateway", *args])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert problem in capsys.readouterr().err


ROUTED = ["--worker", "a=http://127.0.0.1:1", "--worker", "b=http://127.0.0.1:2"]


@pytest.mark.parametrize(
    ("args", "problem"),
    [
        (["--cost-queue-weight", "-1"], "queue weight must be zero or positive"),
        (["--cost-queue-weight", "nan"], "must be a finite number"),
        (["--cost-prefill-ms-per-token", "0"], "prefill ms per token must be a positive number"),
        (["--cost-decode-ms-per-token", "inf"], "must be a finite number"),
        (["--cost-bytes-per-token", "four"], "invalid number"),
        (["--cost-bytes-per-token", "-4"], "bytes per token must be at least 1"),
        (["--cost-bytes-per-token", "1e-310"], "bytes per token must be at least 1"),
        (["--cost-default-output-tokens", "0"], "default output tokens must be from 1 to"),
        (["--cost-default-output-tokens", "9" * 400], "default output tokens must be from 1 to"),
        (["--policy", "cost-aware"], "needs --prefix-index-bytes"),
    ],
)
def test_bad_cost_settings_exit_before_listening(monkeypatch, capsys, args, problem) -> None:
    monkeypatch.setattr(sys, "argv", ["gateway", *ROUTED, *args])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert problem in capsys.readouterr().err


@pytest.mark.parametrize(
    ("policy", "logged"),
    [
        ("least-request", {"work_estimate"}),
        ("round-robin", {"work_estimate"}),
        ("prefix-aware", {"affinity", "work_estimate"}),
        ("prefix-hash", {"affinity", "work_estimate"}),
        ("cost-aware", {"cost"}),
    ],
)
def test_startup_log_shows_only_the_settings_the_policy_uses(monkeypatch, caplog, policy, logged) -> None:
    monkeypatch.setattr(gateway_main, "configure_logging", lambda component: None)
    monkeypatch.setattr(gateway_main.uvicorn, "run", lambda *a, **kw: None)
    args = [*ROUTED, "--policy", policy, "--prefix-index-bytes", "768000", "--cost-bytes-per-token", "7.25"]
    monkeypatch.setattr(sys, "argv", ["gateway", *args])
    with caplog.at_level(logging.INFO, logger="gateway"):
        main()
    [listening] = [r for r in caplog.records if r.getMessage() == "listening"]
    fields = listening.fields  # type: ignore[attr-defined]
    assert {"affinity", "cost", "work_estimate"} & set(fields) == logged
    estimate = fields["cost"] if policy == "cost-aware" else fields["work_estimate"]
    assert estimate["bytes_per_token"] == 7.25
    assert "admission" not in fields and fields["retries"] == 1


@pytest.mark.parametrize(
    ("args", "index"),
    [
        (["--prefix-index-bytes", "768000"], {"feed": "none", "speculation": "lru"}),  # what job scripts already pass
        (["--prefix-index-bytes", "768000", "--index-speculation", "lru"], {"feed": "none", "speculation": "lru"}),
        (["--index-speculation", "in-flight"], {"feed": "none", "speculation": "in-flight"}),
        (["--index-speculation", "none"], {"feed": "none", "speculation": "none"}),
        (
            ["--index-speculation", "in-flight", "--benchmark-route-diagnostics"],
            {"feed": "none", "speculation": "in-flight"},
        ),
    ],
)
def test_startup_log_shows_how_the_index_works(monkeypatch, caplog, args, index) -> None:
    monkeypatch.setattr(gateway_main, "configure_logging", lambda component: None)
    monkeypatch.setattr(gateway_main.uvicorn, "run", lambda *a, **kw: None)
    monkeypatch.setattr(sys, "argv", ["gateway", *ROUTED, "--policy", "cost-aware", *args])
    with caplog.at_level(logging.INFO, logger="gateway"):
        main()
    [listening] = [r for r in caplog.records if r.getMessage() == "listening"]
    fields = listening.fields  # type: ignore[attr-defined]
    assert fields["index"] == index
    assert fields.get("prefix_index_bytes") == (768000 if index["speculation"] == "lru" else None)


def test_the_limit_and_retries_reach_the_gateway(monkeypatch, caplog) -> None:
    monkeypatch.setattr(gateway_main, "configure_logging", lambda component: None)
    monkeypatch.setattr(gateway_main.uvicorn, "run", lambda *a, **kw: None)
    built: list[tuple] = []
    build_app = gateway_main.build_app
    monkeypatch.setattr(gateway_main, "build_app", lambda *a: built.append(a) or build_app(*a))
    monkeypatch.setattr(sys, "argv", ["gateway", *ROUTED, "--max-in-flight", "18", "--retries", "0"])
    with caplog.at_level(logging.INFO, logger="gateway"):
        main()
    [listening] = [r for r in caplog.records if r.getMessage() == "listening"]
    assert (listening.fields["admission"], listening.fields["retries"]) == ({"max_in_flight": 18}, 0)
    [(proxy, router, *_)] = built
    assert (proxy.cfg.retries, router.max_in_flight) == (0, 18)


# --- Cache events and shadow views

EVENTS = [
    "--worker-events",
    "a=ipc:///tmp/a.pub,ipc:///tmp/a.rep",
    "--worker-events",
    "b=tcp://127.0.0.1:1,tcp://127.0.0.1:2",
]


@pytest.fixture
def tokenizer(tmp_path) -> list[str]:
    spec = {"model": {"type": "BPE", "vocab": {"a": 0}}, "decoder": {"type": "ByteLevel"}}
    path = tmp_path / "tokenizer.json"
    path.write_text(json.dumps(spec))
    return ["--index-tokenizer", str(path)]


def fails(monkeypatch, capsys, args: list[str]) -> str:
    monkeypatch.setattr(sys, "argv", ["gateway", *args])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    return capsys.readouterr().err


@pytest.mark.parametrize(
    ("args", "problem"),
    [
        (["--index-shadow", "events/in-flight"], "--index-shadow needs --worker"),
        ([*ROUTED, "--index-shadow", "events"], "expected FEED/SPECULATION"),
        ([*ROUTED, "--index-shadow", "gossip/none"], "expected FEED/SPECULATION"),
        ([*ROUTED, "--index-shadow", "none/lru"], "none/lru needs --prefix-index-bytes"),
        ([*ROUTED, "--index-shadow", "none/none", "--index-shadow", "none/none"], "given twice"),
        ([*ROUTED, "--index-shadow", "events/none"], "one --worker-events for each --worker"),
        ([*ROUTED, "--index-shadow", "events/none", *EVENTS[:2]], "one --worker-events for each --worker"),
        ([*ROUTED, "--index-shadow", "events/none", *EVENTS, *EVENTS[:2]], "one --worker-events for each --worker"),
        ([*ROUTED, "--index-shadow", "events/none", *EVENTS], "need --index-tokenizer"),
        ([*ROUTED, *EVENTS], "no effect without a view that uses events"),
        ([*ROUTED, "--worker-events", "a=ipc:///tmp/a.pub"], "expected ID=EVENTS,REPLAY"),
        ([*ROUTED, "--worker-events", "a=tcp://*:5557,tcp://*:5558"], "expected ID=EVENTS,REPLAY"),
        ([*ROUTED, "--worker-events", "a=tcp://gpu-1:5557,tcp://gpu-1:5558"], "tcp://IPV4:PORT"),
        ([*ROUTED, "--index-shadow", "events/lru"], "--index-shadow events/lru is not possible"),
        (
            [
                *ROUTED,
                "--index-shadow",
                "events/none",
                *EVENTS[:2],
                "--worker-events",
                "b=ipc:///tmp/a.pub,ipc:///tmp/b",
            ],
            "the same address twice",
        ),
        ([*ROUTED, "--worker-events", f"a=ipc:///tmp/a,ipc:///{'x' * 103}"], "at most 103 bytes"),
    ],
)
def test_bad_event_settings_exit_before_listening(monkeypatch, capsys, args, problem) -> None:
    assert problem in fails(monkeypatch, capsys, args)


def test_events_with_a_speculation_that_hides_evictions_are_refused(monkeypatch, capsys, tokenizer) -> None:
    args = [*ROUTED, *EVENTS, *tokenizer, "--index-shadow", "events/lru", "--prefix-index-bytes", "4096"]
    assert "--index-shadow events/lru is not possible with events" in fails(monkeypatch, capsys, args)


def test_events_need_no_size_and_assume_prompts_in_flight(monkeypatch, caplog, tokenizer) -> None:
    monkeypatch.setattr(gateway_main, "configure_logging", lambda component: None)
    monkeypatch.setattr(gateway_main.uvicorn, "run", lambda *a, **kw: None)
    for extra, want in (
        ([], {"feed": "events", "speculation": "in-flight"}),
        (["--index-speculation", "none"], {"feed": "events", "speculation": "none"}),
        # The size is for the shadow view, not a hint to guess with lru.
        (
            ["--index-shadow", "none/lru", "--prefix-index-bytes", "4096"],
            {"feed": "events", "speculation": "in-flight"},
        ),
    ):
        caplog.clear()
        args = [*ROUTED, "--policy", "cost-aware", "--index-feed", "events", *EVENTS, *tokenizer, *extra]
        monkeypatch.setattr(sys, "argv", ["gateway", *args])
        with caplog.at_level(logging.INFO, logger="gateway"):
            main()
        [listening] = [r for r in caplog.records if r.getMessage() == "listening"]
        assert listening.fields["index"] == want  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("args", "problem"),
    [
        (["--index-feed", "events"], "--index-feed needs --worker"),
        ([*ROUTED, "--index-feed", "events"], "one --worker-events for each --worker"),
        ([*ROUTED, "--index-feed", "events", "--prefix-index-bytes", "4096"], "has no effect"),
    ],
)
def test_bad_feed_settings_exit_before_listening(monkeypatch, capsys, args, problem) -> None:
    assert problem in fails(monkeypatch, capsys, args)


def test_routing_on_events_refuses_lru(monkeypatch, capsys, tokenizer) -> None:
    lru = ["--index-speculation", "lru", "--prefix-index-bytes", "4096"]
    error = fails(monkeypatch, capsys, [*ROUTED, "--index-feed", "events", *EVENTS, *tokenizer, *lru])
    assert "--index-speculation lru is not possible with events" in error


def test_an_unusable_tokenizer_exits_before_listening(monkeypatch, capsys, tmp_path) -> None:
    (tmp_path / "t.json").write_text("{}")
    args = [*ROUTED, *EVENTS, "--index-shadow", "events/none", "--index-tokenizer", str(tmp_path / "t.json")]
    assert "cannot read the tokenizer" in fails(monkeypatch, capsys, args)


def test_a_missing_package_is_named(monkeypatch, capsys, tokenizer) -> None:
    monkeypatch.delitem(sys.modules, "gateway.kvevents", raising=False)
    monkeypatch.setitem(sys.modules, "zmq", None)  # importing it now fails
    error = fails(monkeypatch, capsys, [*ROUTED, *EVENTS, *tokenizer, "--index-shadow", "events/none"])
    assert "need the package zmq" in error and "uv sync --group events" in error


def test_startup_log_names_the_shadow_views(monkeypatch, caplog, tokenizer) -> None:
    monkeypatch.setattr(gateway_main, "configure_logging", lambda component: None)
    monkeypatch.setattr(gateway_main.uvicorn, "run", lambda *a, **kw: None)
    shadows = ["--index-shadow", "events/in-flight", "--index-shadow", "events/none"]
    args = [*ROUTED, "--policy", "cost-aware", "--prefix-index-bytes", "768000", *shadows, *EVENTS, *tokenizer]
    monkeypatch.setattr(sys, "argv", ["gateway", *args])
    with caplog.at_level(logging.INFO, logger="gateway"):
        main()
    [listening] = [r for r in caplog.records if r.getMessage() == "listening"]
    fields = listening.fields  # type: ignore[attr-defined]
    assert fields["index"] == {"feed": "none", "speculation": "lru"}, "what routes"
    assert fields["shadows"] == ["events/in-flight", "events/none"]
