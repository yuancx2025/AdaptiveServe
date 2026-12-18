"""Join nvidia-smi clock samples to measured run windows.

Example: python benchmarks/gpu_clocks.py experiments/raw/week2-replicas \
    --timezone America/New_York
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

# NVIDIA NVML clock-event reason masks.
SW_POWER_CAP = 0x04
THERMAL = 0x20 | 0x40


def read_rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream, skipinitialspace=True))


def write_summary(run: Path, timezone: ZoneInfo) -> None:
    placement = {row["gpu_uuid"]: row["worker"] for row in read_rows(run / "placement.csv")}
    events = read_rows(run / "events.csv")
    ends = {row["detail"]: float(row["unix_time"]) for row in events if row["event"] == "run_end"}
    samples = defaultdict(list)
    for row in read_rows(run / "gpu.csv"):
        if row["uuid"] in placement:
            timestamp = datetime.strptime(row["timestamp"], "%Y/%m/%d %H:%M:%S.%f").replace(tzinfo=timezone)
            reason = row.get("clocks_event_reasons.active") or row["clocks_throttle_reasons.active"]
            samples[row["uuid"]].append(
                (
                    timestamp.timestamp(),
                    int(row["clocks.current.sm [MHz]"]),
                    float(row["power.draw [W]"]),
                    int(row["temperature.gpu"]),
                    int(reason, 16),
                )
            )

    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(
        (
            "run",
            "worker",
            "gpu",
            "samples",
            "sm_p10_mhz",
            "sm_median_mhz",
            "sm_p90_mhz",
            "power_median_w",
            "temperature_max_c",
            "sw_power_cap_samples",
            "thermal_samples",
        )
    )
    for event in events:
        name = event["detail"]
        if event["event"] != "run_start" or name not in ends:
            continue
        start = float(event["unix_time"])
        for gpu, worker in sorted(placement.items(), key=lambda item: item[1]):
            window = [row for row in samples[gpu] if start <= row[0] <= ends[name]]
            if not window:
                raise ValueError(f"no GPU samples for {name}/{worker}; check the timestamp timezone")
            clocks = sorted(row[1] for row in window)
            writer.writerow(
                (
                    name,
                    worker,
                    gpu,
                    len(window),
                    clocks[math.ceil(0.1 * len(clocks)) - 1],
                    median(clocks),
                    clocks[math.ceil(0.9 * len(clocks)) - 1],
                    round(median(row[2] for row in window), 2),
                    max(row[3] for row in window),
                    sum(bool(row[4] & SW_POWER_CAP) for row in window),
                    sum(bool(row[4] & THERMAL) for row in window),
                )
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--timezone", required=True, help="IANA timezone used by nvidia-smi timestamps")
    args = parser.parse_args()
    write_summary(args.run, ZoneInfo(args.timezone))


if __name__ == "__main__":
    main()
