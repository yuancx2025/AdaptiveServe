"""What the running gateway itself logged about each index, next to what vLLM reused.

    python -m benchmarks.live_index runs/p2-r1 runs/p2-gateway-restart > live.md

index_replay.py asks every index version again, offline. This reads the answers
the gateway gave while it ran: from the routing view, and from the shadow views
events/none (V2) and events/in-flight (V3). It turns their bytes into tokens with
that gateway's own --cost-bytes-per-token, also if that does not fit the text, and
then rounds down to whole blocks as vLLM does. (The gateway does not round.) No
output contains prompts.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from statistics import mean
from typing import NamedTuple

from benchmarks.index_replay import check_recording, read_log

BLOCK_TOKENS = 64
AFTER_RESTART = 10.0  # seconds
VERSIONS = {"V0": None, "V2": "events/none", "V3": "events/in-flight"}


class Pick(NamedTuple):
    at: float
    errors: dict[str, int]  # predicted minus reused tokens, by version
    elsewhere: bool  # V3 would have chosen another worker


def read_picks(folder: Path) -> tuple[float, list[float], list[Pick]]:
    """The gateway's bytes per token, when it was started, and its picks of
    text requests for which vLLM reported usage."""
    trace = {r["id"]: r for r in map(json.loads, (folder / "trace.jsonl").open())}
    log = read_log(folder / "gateway.log")
    check_recording(folder.name, log)
    started = [row for row in log if row["msg"] == "listening"]
    bytes_per_token = started[0]["cost"]["bytes_per_token"]
    picks = []
    for row in log:
        seen = trace.get(row.get("request_id"))
        if row["msg"] != "request finished" or not seen or seen["kind"] != "text" or seen["cached_tokens"] is None:
            continue
        # vLLM reuses whole blocks, and always computes the last token.
        most = (seen["prompt_tokens"] - 1) // BLOCK_TOKENS
        errors = {}
        for version, shadow in VERSIONS.items():
            matched = row["prefix_matched_bytes"] if shadow is None else row["shadow"][shadow]["matched_bytes"]
            blocks = min(int(matched / bytes_per_token) // BLOCK_TOKENS, most)
            errors[version] = blocks * BLOCK_TOKENS - seen["cached_tokens"]
        elsewhere = row["shadow"][VERSIONS["V3"]]["worker"] != row["worker"]
        picks.append(Pick(row["routed_at"], errors, elsewhere))
    return bytes_per_token, [datetime.fromisoformat(row["time"]).timestamp() for row in started], picks


def split(starts: list[float], picks: list[Pick]) -> dict[str, list[Pick]]:
    if len(starts) < 2:
        return {"all": picks}
    restart = starts[1]
    return {
        "before the restart": [p for p in picks if p.at < restart],
        f"first {AFTER_RESTART:.0f} s after": [p for p in picks if restart <= p.at < restart + AFTER_RESTART],
        "later": [p for p in picks if p.at >= restart + AFTER_RESTART],
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("folders", nargs="+", type=Path)
    args = p.parse_args()
    print("Mean absolute error in tokens. In brackets: requests more than one block too short / too long.\n")
    print("| Run | Part | Bytes per token | Requests | V0 | V2 | V3 | V3 would pick another worker |")
    print("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for folder in args.folders:
        bytes_per_token, starts, picks = read_picks(folder)
        for part, some in split(starts, picks).items():
            if not some:
                continue
            cells = [folder.name, part, f"{bytes_per_token:g}", str(len(some))]
            for version in VERSIONS:
                errors = [p.errors[version] for p in some]
                short = mean(e < -BLOCK_TOKENS for e in errors)
                long = mean(e > BLOCK_TOKENS for e in errors)
                cells.append(f"{mean(map(abs, errors)):.1f} ({short:.1%} / {long:.1%})")
            cells.append(f"{mean(p.elsewhere for p in some):.1%}")
            print(f"| {' | '.join(cells)} |")


if __name__ == "__main__":
    main()
