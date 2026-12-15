from __future__ import annotations

import sys

import pytest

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
    ],
)
def test_bad_prefix_settings_exit_before_listening(monkeypatch, capsys, args, problem) -> None:
    monkeypatch.setattr(sys, "argv", ["gateway", *args])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert problem in capsys.readouterr().err
