"""The figure of Report 05, and a simulation that explains its second kill drill.

    uv run python -m benchmarks.week5_report

Writes into docs/reports/week5/:

requests.svg, requests.csv
    What happened to every request of the GPU matrix, from the committed
    summary.csv: answered in time, answered late, or rejected. MEASURED. The whole
    run, because the summary does not split the rejections by time.

survivor-simulated.csv
    What one replica can do with the traffic of two. SIMULATED and post-hoc: it
    was made after the drill, to explain why the survivor rejected about half of
    the requests and not a quarter.
"""

from __future__ import annotations

import argparse
import csv
import html
from collections import defaultdict
from pathlib import Path
from statistics import mean

from benchmarks.cache_sim import CACHE_BLOCKS, shared_prefix_prompts, simulate
from benchmarks.prefix_workload import sequence
from benchmarks.week5_predict import LIMIT, PREFILL_MS, QUEUE_WEIGHT, TPOT_SLO_MS, TTFT_SLO_MS, WARMUP_S
from gateway.cost import CostModel
from mockworker.prefix_cache import BYTES_PER_TOKEN

SUMMARY = Path("experiments/raw/week5-gpu8/summary.csv")
OUT = Path("docs/reports/week5")

LOADS = {  # in the order of the figure
    "P2_limit-{}_rate24": "P2 at 24 req/s: more than two replicas can serve",
    "P4_limit-{}_rate6": "P4 at 6 req/s: also more than they can serve, larger requests",
    "P2_limit-{}_rate13": "P2 at 13 req/s: normal load (one round)",
}
ARMS = {"off": "No limit", "on": f"Limit {LIMIT}"}
# In time and late have the dashboard's colors (deploy/compose/grafana/dashboard.py).
# Its pale blue for rejected is made for a dark page.
PARTS = {
    "in_time": ("In time: both targets met", "#338ced"),
    "late": ("Answered, but a target missed", "#d28e05"),
    "rejected": ("Rejected at once (429)", "#878787"),
}


def shares() -> list[dict[str, object]]:
    """Mean over the rounds of each cell's shares. They add up to 1."""
    cells = defaultdict(list)
    with SUMMARY.open(newline="") as f:
        for r in csv.DictReader(f):
            rejected = float(r["rejected"] or 0) / int(r["num_prompts"])
            in_time = float(r["goodput_share"])
            parts = {"in_time": in_time, "late": 1 - in_time - rejected, "rejected": rejected}
            cells[r["name"].rpartition("_r")[0]].append(parts)
    out = []
    for load in LOADS:
        for arm in ARMS:
            rounds = cells[load.format(arm)]
            row = {p: round(mean(r[p] for r in rounds), 4) for p in PARTS}
            out.append({"load": load.format(arm), "rounds": len(rounds), **row})
    return out


def text(x: float, y: float, label: str, *, size: int = 13, color: str = "#52514e", anchor: str = "start",
         weight: int = 400) -> str:  # fmt: skip
    return (
        f'<text x="{x:g}" y="{y:g}" font-size="{size}" fill="{color}" text-anchor="{anchor}" '
        f'font-weight="{weight}">{html.escape(label)}</text>'
    )


def figure(rows: list[dict[str, object]]) -> str:
    left, width, bar, ink = 96, 680, 22, "#0b0b0b"
    body = [
        text(16, 28, "With a limit, most requests are answered in time under overload", size=17, color=ink, weight=600),
        text(16, 49, "Share of all requests sent, whole run, mean of three rounds. Measured on two GPUs."),
    ]
    x = 16.0
    for label, color in PARTS.values():
        body += [f'<rect x="{x:g}" y="64" width="12" height="12" rx="2" fill="{color}"/>', text(x + 18, 75, label)]
        x += 44 + 6.6 * len(label)
    top = 104
    bottom = top + 3 * 88 - 14
    for tick in range(0, 101, 25):
        tx = left + width * tick / 100
        body.append(f'<line x1="{tx:g}" x2="{tx:g}" y1="{top + 8}" y2="{bottom}" stroke="#e4e3df"/>')
        body.append(text(tx, bottom + 18, f"{tick}%", size=12, anchor="middle"))
    for i, row in enumerate(rows):
        group, arm = divmod(i, 2)
        y = top + group * 88 + 14 + arm * (bar + 6)
        if arm == 0:
            heading = list(LOADS.values())[group]
            # On the surface color, so that no grid line runs through the words.
            body.append(f'<rect x="{left}" y="{y - 20}" width="{6.9 * len(heading):g}" height="18" fill="#ffffff"/>')
            body.append(text(left, y - 6, heading, color=ink, weight=600))
        body.append(text(left - 10, y + 15, list(ARMS.values())[arm], anchor="end", color=ink))
        x = float(left)
        for part, (label, color) in PARTS.items():
            share = float(row[part])  # type: ignore[arg-type]
            if (w := width * share) < 1:
                continue
            body.append(
                f'<rect x="{x:g}" y="{y}" width="{max(w - 2, 1):.1f}" height="{bar}" rx="3" fill="{color}">'
                f"<title>{html.escape(label)}: {share:.1%}</title></rect>"
            )
            if w >= 40:
                body.append(text(x + 8, y + 15, f"{share:.0%}", size=12, color=ink, weight=600))
            x += w
    height = bottom + 32
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 {height}" width="800" height="{height}" role="img" '
        'font-family="system-ui, -apple-system, Segoe UI, Helvetica, Arial, sans-serif" '
        'aria-label="Stacked bars: share of requests in time, late and rejected, with and without a limit. '
        'The values are in requests.csv.">\n'
        f'<rect width="800" height="{height}" fill="#ffffff"/>\n' + "\n".join(body) + "\n</svg>\n"
    )


# (what, replicas, prefix cache per replica in 64-token blocks, shared prefixes in the traffic)
SURVIVOR = (
    ("two replicas, before the kill", 2, CACHE_BLOCKS, 80),
    ("one replica with all 80 prefixes: the drill", 1, CACHE_BLOCKS, 80),
    ("the same with twice the cache", 1, 2 * CACHE_BLOCKS, 80),
    ("one replica with only its own 40 prefixes", 1, CACHE_BLOCKS, 40),
)


def survivor(what: str, replicas: int, cache_blocks: int, prefixes: int, seeds: int = 4) -> dict[str, object]:
    """P2 at 13 req/s with the limit, as in the drill. It starts with empty
    caches, and so only the requests after the warm-up are compared."""
    rate, requests, runs = 13, 13 * 120, []
    for seed in range(1, seeds + 1):
        prompts = shared_prefix_prompts(sequence(prefixes, 0.0, requests, seed), 3072, 192)
        cost = CostModel(queue_weight=QUEUE_WEIGHT, bytes_per_token=BYTES_PER_TOKEN)
        runs.append(
            simulate(
                "cost-aware", prompts, 64, 0, workers=replicas, cache_blocks=cache_blocks, prefill_ms=PREFILL_MS,
                rate=rate, seed=seed, cost=cost, slo_ttft_ms=TTFT_SLO_MS, slo_tpot_ms=TPOT_SLO_MS,
                max_in_flight=LIMIT, warmup_ms=WARMUP_S * 1000,
            )
        )  # fmt: skip
    after = {k: round(mean(r[k] for r in runs), 4) for k in ("hit", "rejected_after", "good_share_after")}
    return {
        "case": what,
        "replicas": replicas,
        "cache_tokens_per_replica": cache_blocks * 64,
        "prefixes": prefixes,
        **after,
        "answered_per_s_after": round(rate * (1 - after["rejected_after"]), 2),
    }


def write_csv(path: Path, rows: list[dict[str, object]]) -> None:
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args()
    rows = shares()
    write_csv(OUT / "requests.csv", rows)
    (OUT / "requests.svg").write_text(figure(rows))
    cases = [survivor(*case) for case in SURVIVOR]
    write_csv(OUT / "survivor-simulated.csv", cases)
    for row in (*rows, *cases):
        print(row)


if __name__ == "__main__":
    main()
