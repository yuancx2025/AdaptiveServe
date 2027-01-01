from __future__ import annotations

import json
import sys

import pytest

from benchmarks.live_index import main, read_picks


def test_errors_are_what_the_gateway_had_at_its_own_setting(tmp_path, monkeypatch, capsys) -> None:
    """Two requests before a gateway restart and one after it, counted by hand.
    The gateway took 4 bytes for a token."""
    folder = tmp_path / "run"
    folder.mkdir()
    trace, log = [], []

    def starts(second: int) -> None:
        log.append({"msg": "listening", "time": f"2026-12-22T00:00:{second:02}+00:00", "cost": {"bytes_per_token": 4}})

    def request(name: str, second: float, cached: int | None, v0: int, v2: int, v3: int, v3_worker: str = "a") -> None:
        trace.append({"id": name, "kind": "text", "prompt_tokens": 641, "cached_tokens": cached})
        shadow = {
            "events/none": {"matched_bytes": v2 * 4, "worker": "a"},
            "events/in-flight": {"matched_bytes": v3 * 4, "worker": v3_worker},
        }
        row = {"msg": "request finished", "request_id": name, "worker": "a", "prefix_matched_bytes": v0 * 4}
        log.append(row | {"routed_at": 1797897600 + second, "shadow": shadow})

    starts(0)
    request("r1", 1, cached=640, v0=640, v2=0, v3=640)
    request("r2", 2, cached=320, v0=600, v2=350, v3=320)  # 600 tokens are 9 whole blocks, 350 are 5
    request("cancelled", 3, cached=None, v0=0, v2=0, v3=0)
    starts(10)
    request("r3", 11, cached=640, v0=0, v2=640, v3=9999, v3_worker="b")  # never more than the prompt
    for name, rows in (("trace.jsonl", trace), ("gateway.log", ["not JSON", *log])):
        lines = [r if isinstance(r, str) else json.dumps(r) for r in rows]
        (folder / name).write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(sys, "argv", ["live_index", str(folder)])
    main()
    rows = [line.split(" | ")[1:] for line in capsys.readouterr().out.splitlines() if line.startswith("| run")]
    assert rows == [
        ["before the restart", "4", "2", "128.0 (0.0% / 50.0%)", "320.0 (50.0% / 0.0%)", "0.0 (0.0% / 0.0%)", "0.0% |"],
        ["first 10 s after", "4", "1", "640.0 (100.0% / 0.0%)", "0.0 (0.0% / 0.0%)", "0.0 (0.0% / 0.0%)", "100.0% |"],
    ], "and no row for a part without requests"


@pytest.mark.parametrize(
    ("row", "problem"),
    [
        ({"msg": "listening", "admission": {"max_in_flight": 18}}, "without --max-in-flight"),
        ({"msg": "request finished", "request_id": "r", "first_worker": "b"}, "with --retries 0"),
    ],
)
def test_a_run_with_a_limit_or_a_retry_is_refused(tmp_path, row, problem: str) -> None:
    """A retry leaves every view one worker to name, so they would all seem to agree."""
    (tmp_path / "trace.jsonl").write_text("")
    (tmp_path / "gateway.log").write_text(json.dumps(row) + "\n")
    with pytest.raises(ValueError, match=problem):
        read_picks(tmp_path)
