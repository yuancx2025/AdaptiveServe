"""Predicts the Week 5 runs. SIMULATED: no number here is a measurement.

    uv run python -m benchmarks.week5_predict --csv experiments/predictions/week5/cells.csv

One row per load, with and without the limit: the cells of
deploy/slurm/week5-admission.sbatch (a test keeps the two in step). The gateway's
router and its limit are the real ones; the engines are cache_sim's.

The primary result is fixed here, before the GPU runs: the share of ALL requests
sent after the first 30 s that met both SLOs. A rejected request counts as a miss.
Times that share, the offered rate gives the goodput. Dividing by the run's duration
instead would punish the arm without a limit twice, because its backlog also makes
the run longer.
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from pathlib import Path
from statistics import mean

from benchmarks.cache_sim import simulate, workload
from gateway.cost import CostModel
from mockworker.prefix_cache import BYTES_PER_TOKEN

LIMIT = 18
WARMUP_S = 30
TTFT_SLO_MS, TPOT_SLO_MS = 1000, 40
PREFILL_MS = 0.07256  # per uncached prompt token, as in Week 4
QUEUE_WEIGHT = 0.1  # Week 4's frozen α


@dataclass(frozen=True)
class Cell:
    workload: str
    rate: int
    seconds: int
    rounds: int  # on the GPUs

    @property
    def requests(self) -> int:
        return self.rate * self.seconds


# Above capacity, above capacity with large requests, and below it. P2 serves about 20
# requests per second, so 20 itself is a bad choice: there the arm without a limit
# does well or badly by luck (15.4 to 19.4 in goodput over six seeds).
CELLS = (Cell("P2", 24, 120, 3), Cell("P4", 6, 150, 3), Cell("P2", 13, 120, 1))


def run(cell: Cell, limit: int, seed: int) -> dict[str, float]:
    """Within a seed, both arms get the same prompts at the same times."""
    prompts, outputs = workload(cell.workload, cell.requests, seed)
    result = simulate(
        "cost-aware",
        prompts,
        outputs,
        0,
        prefill_ms=PREFILL_MS,
        rate=cell.rate,
        seed=seed,
        cost=CostModel(queue_weight=QUEUE_WEIGHT, bytes_per_token=BYTES_PER_TOKEN),
        slo_ttft_ms=TTFT_SLO_MS,
        slo_tpot_ms=TPOT_SLO_MS,
        max_in_flight=limit,
        warmup_ms=WARMUP_S * 1000,
    )
    result["goodput_after"] = result["good_share_after"] * cell.rate
    result["goodput"] = result["good_share"] * cell.rate
    return result


COLUMNS = ("goodput_after", "good_share_after", "rejected", "p95_ttft_after", "goodput", "p95_ttft", "req_s", "hit",
           "spill")  # fmt: skip


def rows(seeds: int, limits: tuple[int, ...] = (0, LIMIT)) -> list[dict[str, object]]:
    out = []
    for cell in CELLS:
        for limit in limits:
            runs = [run(cell, limit, seed) for seed in range(1, seeds + 1)]
            row: dict[str, object] = {
                "workload": cell.workload,
                "rate": cell.rate,
                "limit": limit or "off",
                "requests": cell.requests,
                "seeds": seeds,
            }
            row |= {c: round(mean(r[c] for r in runs), 4) for c in COLUMNS}
            row["goodput_after_min"] = round(min(r["goodput_after"] for r in runs), 4)
            row["goodput_after_max"] = round(max(r["goodput_after"] for r in runs), 4)
            out.append(row)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seeds", type=int, default=5)
    ap.add_argument("--limits", type=int, nargs="+", default=[0, LIMIT], help="0 = no limit")
    ap.add_argument("--csv", type=Path, help="also write the table here")
    args = ap.parse_args()
    table = rows(args.seeds, tuple(args.limits))
    print(f"SIMULATED, mean of {args.seeds} seeds. After = requests sent {WARMUP_S} s or more after the first.")
    print(
        f"{'':16}{'goodput after (range)':>28}{'rejected':>10}{'p95 TTFT after':>16}"
        f"{'full run: goodput':>19}{'p95':>8}{'req/s':>8}{'hits':>8}{'spill':>8}"
    )
    for r in table:
        print(
            f"{r['workload']} @ {r['rate']:>2} {r['limit']!s:>4}  "
            f"{r['goodput_after']:>10.2f} ({r['goodput_after_min']:.2f}–{r['goodput_after_max']:.2f})".ljust(44)
            + f"{r['rejected']:>10.1%}{r['p95_ttft_after']:>13.0f} ms{r['goodput']:>19.2f}{r['p95_ttft']:>8.0f}"
            f"{r['req_s']:>8.2f}{r['hit']:>8.1%}{r['spill']:>8.1%}"
        )
    if args.csv:
        args.csv.parent.mkdir(parents=True, exist_ok=True)
        with args.csv.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(table[0]))
            writer.writeheader()
            writer.writerows(table)


if __name__ == "__main__":
    main()
