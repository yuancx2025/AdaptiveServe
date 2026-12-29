"""Post-hoc P4 simulation of the exact measured length and send-offset arrays."""

from __future__ import annotations

import argparse
from pathlib import Path
from statistics import mean

from benchmarks.cache_sim import simulate, text
from benchmarks.week4_posthoc import cohort, detailed
from benchmarks.week4_report import read_json, write_csv
from benchmarks.week4_screen import COST, Probe

RAW = Path("experiments/raw/w4-main-controls-retry/results")


def replay(output):
    rows = []
    for p in sorted(RAW.glob("P4_*.json")):
        _, policy, _, round_ = p.stem.split("_")
        result = read_json(p)
        req = detailed(result)
        measured = cohort(req, 0, result["duration"])
        variants = ("frozen", "early_prefill", "decode_decay", "both") if policy == "cost-aware" else ("frozen",)
        for variant in variants:
            probe = Probe()
            predicted = simulate(
                policy,
                [text("u", i, r["input"]) for i, r in enumerate(req)],
                [r["output"] for r in req],
                0,
                rate=5,
                cost=COST,
                arrival_offsets_ms=[r["send"] * 1000 for r in req],
                slo_ttft_ms=1000,
                slo_tpot_ms=40,
                dispatch_probe=probe,
                progress_model=variant,
            )
            rows.append(
                {
                    "policy": policy,
                    "variant": variant,
                    "round": round_,
                    "simulated": True,
                    "gpu_p95_ttft_ms": measured["p95_ttft_ms"],
                    "sim_p95_ttft_ms": predicted["p95_ttft"],
                    "gpu_goodput": measured["goodput_per_original_duration"],
                    "sim_goodput": predicted["goodput"],
                    "gpu_throughput": result["request_throughput"],
                    "sim_throughput": predicted["req_s"],
                    "gpu_p50_tpot_ms": measured["p50_tpot_ms"],
                    "sim_p50_tpot_ms": predicted["p50_tpot"],
                    "sim_dispatch_running": mean(r["running"] for r in probe.rows),
                    "sim_dispatch_waiting": mean(r["waiting"] for r in probe.rows),
                    "note": "GPU sample-time occupancy is not dispatch-time occupancy",
                }
            )
    output.mkdir(parents=True, exist_ok=True)
    write_csv(output / "p4-replay.csv", rows)
    for policy, variant in sorted({(r["policy"], r["variant"]) for r in rows}):
        rs = [r for r in rows if (r["policy"], r["variant"]) == (policy, variant)]
        print(
            policy,
            variant,
            *(
                round(mean(r[k] for r in rs), 2)
                for k in ("gpu_p95_ttft_ms", "sim_p95_ttft_ms", "gpu_goodput", "sim_goodput")
            ),
        )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, required=True)
    replay(p.parse_args().output)


if __name__ == "__main__":
    main()
