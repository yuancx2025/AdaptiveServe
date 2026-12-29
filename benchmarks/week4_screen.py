"""CPU-only, predeclared P5 mechanism screen. All results are SIMULATED.

python -m benchmarks.week4_screen --output docs/reports/week4-followup/screen
Only coverage (not performance) selects a workload. This never launches GPUs.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import platform
import random
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

from benchmarks.cache_sim import Engine, shared_prefix_prompts, simulate
from gateway.cost import CostModel
from gateway.kvindex import BLOCK_BYTES, read_prompt
from gateway.proxy import Selection
from gateway.router import Affinity, Candidate, Router, least_request, prefix_aware

SEEDS = (4101, 4102, 4103)
RATES = (6, 8, 10)
CANDIDATES = {"C0": 80, "C1": 160, "C2": 240}
MEASURED, PRELUDE_MS, EPOCH_MS = 1600, 60_000, 30_000
PREFIX_BYTES = 3072 * 4
AFFINITY_ONLY = Affinity(load_gap=1_000_000)
COST = CostModel(queue_weight=0.1, bytes_per_token=4)
WEIGHTS = [r**-1.4 for r in range(1, 81)]
PROB = [w / sum(WEIGHTS) for w in WEIGHTS]


@dataclass(frozen=True)
class Job:
    ordinal: int
    at_ms: float
    prefix: int
    rank: int
    episode: int
    epoch: int
    output: int
    measured: bool


@dataclass(frozen=True)
class Activation:
    episode: int
    prefix: int
    epoch: int
    rank: int
    initial: bool
    inactive_ms: int | None


def trace(candidate: str, rate: int, seed: int, measured: int = MEASURED):
    """Construct one continuous Poisson stream and deterministic rank schedule."""
    if candidate not in CANDIDATES or rate <= 0 or measured < 1:
        raise ValueError("invalid trace parameters")
    rng_a, rng_p, rng_o, rng_r = (random.Random(f"p5-v1:{seed}:{k}") for k in ("arrivals", "prefix", "output", "rank"))
    pool = list(range(CANDIDATES[candidate]))
    rng_r.shuffle(pool)
    blocks = [pool[i : i + 40] for i in range(0, len(pool), 40)]
    schedule, activations, jobs = {}, [], []
    active, last_exit = {}, {}
    previous = set()
    epoch = -1

    def activate(e, p, rank):
        a = Activation(
            len(activations), p, e, rank, e == 0, None if p not in last_exit else e * EPOCH_MS - last_exit[p]
        )
        activations.append(a)
        active[p] = a.episode

    def advance(e):
        nonlocal previous
        if candidate == "C0":
            ranks = pool
        else:
            retained = blocks[e % len(blocks)]
            entering = blocks[(e + 1) % len(blocks)]
            rng_r.shuffle(entering)
            ranks = [p for pair in zip(entering, retained, strict=True) for p in pair]
        current = set(ranks)
        for p in previous - current:
            last_exit[p] = e * EPOCH_MS
            del active[p]
        for rank, p in enumerate(ranks, 1):
            if p not in active:
                activate(e, p, rank)
        previous = current
        schedule[e] = tuple((p, active[p]) for p in ranks)

    t, count = 0.0, 0
    while count < measured:
        target = int(t // EPOCH_MS)
        while epoch < target:
            epoch += 1
            advance(epoch)
        rank = rng_p.choices(range(1, 81), weights=WEIGHTS, k=1)[0]
        p, ep = schedule[epoch][rank - 1]
        is_measured = t >= PRELUDE_MS
        jobs.append(Job(len(jobs), t, p, rank, ep, epoch, 64 if rng_o.random() < 0.75 else 384, is_measured))
        count += is_measured
        t += rng_a.expovariate(rate) * 1000
    return jobs, activations, schedule


def mock_match(engine: Engine, blocks: tuple[bytes, ...]) -> int:
    """Observe simulated cache truth without touching LRU or counters."""
    n = 0
    for key in blocks[:-1]:
        if key not in engine.cache._held and key not in engine.cache._idle:
            break
        n += BLOCK_BYTES
    return n


class Probe:
    def __init__(self):
        self.rows = []

    def __call__(self, router: Router, engines: dict[str, Engine], ordinal, now, prompt, output):
        # Read only. All simulated workers are healthy and epochs have already
        # been initialized by matches; no live health changes are modeled.
        request = read_prompt("/v1/completions", json.dumps({"prompt": prompt.decode(), "max_tokens": output}).encode())
        states = router.registry.states
        n = len(states)
        rotated = [states[(router._last + 1 + i) % n] for i in range(n)]
        assert router.index is not None and all(s.health == "up" for s in rotated)
        candidates = [Candidate(s, router.index.match(s.worker.id, s.transitions, request)) for s in rotated]
        matches = {c.state.worker.id: c.matched_bytes for c in candidates}
        truth = {wid: mock_match(engine, request.blocks) for wid, engine in engines.items()}
        queues = {
            c.state.worker.id: router.cost.score(
                c.state.reserved_prefill_tokens, c.state.reserved_decode_tokens, request, c.matched_bytes
            ).queue
            for c in candidates
        }
        affinity, _ = prefix_aware(candidates, request, AFFINITY_ONLY)
        lr, _ = least_request(candidates, request)
        gap8, _ = prefix_aware(candidates, request)
        aid, am = affinity.state.worker.id, affinity.matched_bytes
        opportunity = am >= AFFINITY_ONLY.min_match_bytes and any(m < am for m in matches.values())
        conflict = opportunity and any(m < am and queues[w] < queues[aid] for w, m in matches.items())
        inflight = {s.worker.id: s.in_flight for s in states}
        running = sum(len(e.running) for e in engines.values())
        waiting = sum(len(e.waiting) for e in engines.values())

        def record(selection: Selection):
            wid = selection.worker.id
            assert selection.prefix_matched_bytes == matches[wid]
            self.rows.append(
                {
                    "ordinal": ordinal,
                    "at_ms": now,
                    "worker": wid,
                    "matches": [matches[w] for w in sorted(matches)],
                    "truth": [truth[w] for w in sorted(truth)],
                    "affinity_match": am,
                    "chosen_match": matches[wid],
                    "opportunity": opportunity,
                    "conflict": conflict,
                    "diversion": opportunity and matches[wid] < am,
                    "gap8_disagree": gap8.state.worker.id != wid,
                    "least_disagree": lr.state.worker.id != wid,
                    "equal_no_match_disagree": wid != aid and not (opportunity and matches[wid] < am),
                    "running": running,
                    "waiting": waiting,
                    "inflight": sum(inflight.values()),
                }
            )

        return record


def csv_write(path, rows):
    if rows:
        with path.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


def episodes(jobs, activations, schedule, dispatches):
    """One row per activation, including zero-traffic introductions."""
    by_ep = defaultdict(list)
    for job, row in zip(jobs, dispatches, strict=True):
        assert job.ordinal == row["ordinal"]
        by_ep[job.episode].append((job, row))
    expected_exposure = defaultdict(float)
    for job in jobs:
        for rank, (_, ep) in enumerate(schedule[job.epoch], 1):
            expected_exposure[ep, job.measured, job.epoch] += PROB[rank - 1]
    out = []
    for a in activations:
        records = by_ep[a.episode]
        # Explicit phase records, even when no request selected this prefix.
        for epoch, ranklist in schedule.items():
            ranks = [i for i, (_, ep) in enumerate(ranklist, 1) if ep == a.episode]
            if not ranks:
                continue
            phase = "entry" if epoch == a.epoch else "retained"
            cohort = epoch * EPOCH_MS >= PRELUDE_MS
            hits = [(j, r) for j, r in records if j.epoch == epoch]
            match_states = [sum(m >= PREFIX_BYTES for m in r["matches"]) for _, r in hits]
            truth_states = [sum(m >= PREFIX_BYTES for m in r["truth"]) for _, r in hits]
            first_one = next((i for i, m in enumerate(match_states) if m == 1), None)
            dual = next(
                (i for i, m in enumerate(match_states) if first_one is not None and i > first_one and m == 2), None
            )
            out.append(
                {
                    "episode": a.episode,
                    "intro_epoch": a.epoch,
                    "initial": a.initial,
                    "inactive_ms": a.inactive_ms,
                    "intro_rank": a.rank,
                    "epoch": epoch,
                    "rank": ranks[0],
                    "phase": phase,
                    "cohort": "measured" if cohort else "prelude",
                    "expected_requests": round(expected_exposure[a.episode, cohort, epoch], 5),
                    "requests": len(hits),
                    "first_state": match_states[0] if hits else "",
                    "no_full_match": match_states.count(0),
                    "one_full_match": match_states.count(1),
                    "both_full_match": match_states.count(2),
                    "truth_none": truth_states.count(0),
                    "truth_one": truth_states.count(1),
                    "truth_both": truth_states.count(2),
                    "opportunities": sum(r["opportunity"] for _, r in hits),
                    "conflicts": sum(r["conflict"] for _, r in hits),
                    "diversions": sum(r["diversion"] for _, r in hits),
                    "joint_conflict_diversion": sum(r["conflict"] and r["diversion"] for _, r in hits),
                    "first_one_ms": "" if first_one is None else round(hits[first_one][0].at_ms - epoch * EPOCH_MS, 3),
                    "first_dual_after_one_ms": ""
                    if dual is None
                    else round(hits[dual][0].at_ms - hits[first_one][0].at_ms, 3),
                    "one_to_dual_requests": "" if dual is None else dual - first_one,
                    "one_reappeared": dual is not None and 1 in match_states[dual + 1 :],
                }
            )
    return out


def summarize_episodes(rows):
    grouped = defaultdict(list)
    for r in rows:
        rank = r["intro_rank"]
        band = (
            "1" if rank == 1 else "2-5" if rank <= 5 else "6-20" if rank <= 20 else "21-40" if rank <= 40 else "41-80"
        )
        grouped[r["epoch"], r["phase"], r["cohort"], band].append(r)
    out = []
    for (epoch, phase, cohort, band), rs in sorted(grouped.items()):
        counts = Counter(
            "0" if r["requests"] == 0 else "1" if r["requests"] == 1 else "2-4" if r["requests"] < 5 else ">=5"
            for r in rs
        )
        totals = {
            k: sum(r[k] for r in rs)
            for k in ("requests", "opportunities", "conflicts", "diversions", "joint_conflict_diversion")
        }
        bearing = sum(r["requests"] > 0 for r in rs)
        out.append(
            {
                "epoch": epoch,
                "phase": phase,
                "cohort": cohort,
                "intro_rank_band": band,
                "episodes": len(rs),
                "traffic_bearing": bearing,
                "requests_0": counts["0"],
                "requests_1": counts["1"],
                "requests_2_4": counts["2-4"],
                "requests_ge5": counts[">=5"],
                **totals,
                "episodes_with_opportunity": sum(r["opportunities"] > 0 for r in rs),
                "episodes_with_conflict": sum(r["conflicts"] > 0 for r in rs),
                "episodes_with_diversion": sum(r["diversions"] > 0 for r in rs),
                "conflicts_per_episode": totals["conflicts"] / len(rs),
                "conflicts_per_traffic_bearing": totals["conflicts"] / bearing if bearing else "",
                "diversion_given_conflict": totals["joint_conflict_diversion"] / totals["conflicts"]
                if totals["conflicts"]
                else "",
            }
        )
    return out


def run(candidate, rate, seed, output):
    jobs, activations, schedule = trace(candidate, rate, seed)
    prompts = shared_prefix_prompts([j.prefix for j in jobs], 3072, 192)
    # Persist synthetic-only source schedule; never emit prompt text or block keys.
    manifest = {
        "candidate": candidate,
        "rate": rate,
        "seed": seed,
        "generator": "p5-v1",
        "schedule": schedule,
        "activations": [asdict(a) for a in activations],
        "jobs": [asdict(j) for j in jobs],
    }
    encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    stem = f"{candidate}-r{rate}-s{seed}"
    (output / f"{stem}-trace.json").write_bytes(encoded + b"\n")
    probe = Probe()
    simulate(
        "cost-aware",
        prompts,
        [j.output for j in jobs],
        0,
        rate=rate,
        cost=COST,
        arrival_offsets_ms=[j.at_ms for j in jobs],
        dispatch_probe=probe,
    )
    measured = [r for j, r in zip(jobs, probe.rows, strict=True) if j.measured]
    assert len(measured) == MEASURED
    quartiles = [sum(r["diversion"] for r in measured[i * 400 : (i + 1) * 400]) for i in range(4)]
    # Record C0 diagnostic too. Per-phase entries are not the gate denominator.
    per_episode = episodes(jobs, activations, schedule, probe.rows)
    csv_write(output / f"{stem}-episodes.csv", per_episode)
    csv_write(output / f"{stem}-epoch-summary.csv", summarize_episodes(per_episode))
    # Retain request-level counts and boundary/queue context for audit.
    csv_write(
        output / f"{stem}-dispatch.csv",
        [
            {
                **r,
                "cohort": "measured" if j.measured else "prelude",
                "episode": j.episode,
                "rank": j.rank,
                "epoch": j.epoch,
            }
            for j, r in zip(jobs, probe.rows, strict=True)
        ],
    )
    count = sum(quartiles)
    div = [r for r in measured if r["diversion"]]
    entries = [r for r in per_episode if r["cohort"] == "measured" and r["phase"] == "entry" and not r["initial"]]
    result = {
        "candidate": candidate,
        "rate": rate,
        "seed": seed,
        "prelude": len(jobs) - MEASURED,
        "measured": MEASURED,
        "opportunities": sum(r["opportunity"] for r in measured),
        "conflicts": sum(r["conflict"] for r in measured),
        "diversions": count,
        "fraction": count / MEASURED,
        "q1": quartiles[0],
        "q2": quartiles[1],
        "q3": quartiles[2],
        "q4": quartiles[3],
        "coverage_pass": count >= 16 and sum(q > 0 for q in quartiles) >= 2,
        "diversion_epochs": len({int(r["at_ms"] // EPOCH_MS) for r in div}),
        "diversions_first_1s": sum(r["at_ms"] % EPOCH_MS < 1000 for r in div),
        "max_waiting_at_diversion": max((r["waiting"] for r in div), default=0),
        "introductions": len(entries),
        "traffic_bearing": sum(r["requests"] > 0 for r in entries),
        "introductions_ge5": sum(r["requests"] >= 5 for r in entries),
        "entry_requests": sum(r["requests"] for r in entries),
        "intro_conflicts": sum(r["conflicts"] for r in entries),
        "intros_with_conflict": sum(r["conflicts"] > 0 for r in entries),
        "intro_diversions": sum(r["diversions"] for r in entries),
        "intros_with_diversion": sum(r["diversions"] > 0 for r in entries),
        "trace_sha256": hashlib.sha256(encoded + b"\n").hexdigest(),
    }
    print(result, flush=True)
    return result


def decide(rows):
    passing = [rate for rate in RATES if sum(r["coverage_pass"] for r in rows if r["rate"] == rate) >= 2]
    return passing


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output", required=True, type=Path)
    args = ap.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    allrows = []
    winner, eligible, status = None, [], "NO-GO"
    for c in CANDIDATES:
        rows = [run(c, rate, seed, args.output) for rate in RATES for seed in SEEDS]
        allrows += rows
        csv_write(args.output / "screen-summary.csv", allrows)
        passing = decide(rows)
        if passing:
            if c == "C0":
                status = "REVIEW-CONTROL"
            else:
                winner, eligible, status = c, passing, "COVERAGE-PASS-PENDING-BOUNDARY-AUDIT"
            break
    result = {
        "simulated": True,
        "status": status,
        "candidate": winner,
        "rates": eligible,
        "seeds": SEEDS,
        "python": platform.python_version(),
        "cells": len(allrows),
        "not_gpu_approval": True,
        "candidate_boundary_audit": "inspect reported epoch counts and waiting; no automatic hardware approval",
    }
    (args.output / "gate.json").write_text(json.dumps(result, indent=2) + "\n")
    print(result, flush=True)


if __name__ == "__main__":
    main()
