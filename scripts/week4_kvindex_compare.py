"""Paired diagnostic comparison against the exact pre-optimization kvindex.

This is an in-process CPU experiment, not the open-loop HTTP latency gate.
Run with an extracted, verified copy of the old gateway/kvindex.py, optionally
with the private C1 tokenizer trace. Export only aggregate timing and equality.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import random
import statistics
import sys
import time
from pathlib import Path

import httpx

import gateway.kvindex as optimized
import gateway.router as routing
from benchmarks.week4_posthoc import percentile
from gateway.cacheview import CacheView
from gateway.cost import CostModel
from gateway.proxy import RequestState, Worker
from gateway.registry import Registry

ARMS = (
    ("least-request", "least-request", 8),
    ("affinity-only", "prefix-aware", 1_000_000),
    ("prefix-aware", "prefix-aware", 8),
    ("cost-aware", "cost-aware", 8),
)
SCOPE = {"path": "/v1/completions"}


def load_baseline(path):
    spec = importlib.util.spec_from_file_location("_week4_baseline_kvindex", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def body(prompt, output):
    return json.dumps({"prompt": prompt, "max_tokens": output}, separators=(",", ":")).encode()


def workloads(trace_path):
    # Also measure cold/churning requests, not only the repeated mock prefixes
    # of the latency preflight. Never serialize these bodies into results.
    rng = random.Random(5101)
    hot = [body(chr(65 + i % 3) * 32768 + str(i), 4) for i in range(500)]
    mixed = [body(f"{rng.randrange(80):03d}" * 8000 + f"{i:08d}" * 1000, 64 if i % 4 else 384) for i in range(500)]
    cold = [body(f"{i:08d}" * 4096, 64) for i in range(500)]
    result = {"mock_32k": hot, "mixed_32k": mixed, "cold_32k": cold}
    if trace_path:
        rows = [json.loads(line) for line in trace_path.open()]
        assert len(rows) == 734 and sum(row["cohort"] == "measured" for row in rows) == 400
        result["real_tokenizer_c1"] = [body(row["prompt"], row["requested"]) for row in rows]
    return result


def view_of(module, ids):
    """The gateway's view with the module's index in it. The baseline is older
    than CacheView, so it lacks the two methods that an LRU has no work for."""
    index = module.PrefixIndex(ids, 768000)
    if module is not optimized:
        index.release = lambda *_: None
        index.size = lambda worker_id: len(index._workers[worker_id].blocks)
    view = CacheView(ids, "lru", 768000)
    view._assumed = index
    return view, index


def reader_of(module):
    if module is optimized:
        return module.read_prompt

    def read(path, body, index=True, text=False):
        old = module.read_prompt(path, body, index=index)
        return optimized.Prompt(old.size, old.blocks, old.max_tokens)  # the Router reads newer fields

    return read


def drive(module, policy, gap, diagnostics, bodies, expected=None):
    ids = ["replica-a", "replica-b"]
    reg = Registry([Worker(w, httpx.URL("http://" + w)) for w in ids])
    for w in ids:
        reg.record_probe(w, True, "comparison")
    view, index = view_of(module, ids)
    router = routing.Router(
        reg, policy, view, routing.Affinity(gap), CostModel(queue_weight=0.1), benchmark_diagnostics=diagnostics
    )
    times, cpu_times, choices, holds = [], [], [], []
    original = routing.read_prompt
    routing.read_prompt = reader_of(module)
    try:
        for i, payload in enumerate(bodies):
            w0 = time.perf_counter_ns()
            c0 = time.thread_time_ns()
            selection = router.pick(SCOPE, payload)
            c1 = time.thread_time_ns()
            w1 = time.perf_counter_ns()
            assert selection is not None
            times.append((w1 - w0) / 1e6)
            cpu_times.append((c1 - c0) / 1e6)
            choices.append(selection)
            if expected is not None:
                assert selection == expected[i], (policy, diagnostics, i)
            holds.append(RequestState("", "POST", "", 0, worker=selection.worker, selection=selection))
            # Fixed bursts/holding pattern for identical stateful routing.
            if i % 12 == 11:
                for rs in holds:
                    router.release(rs)
                holds.clear()
        for rs in holds:
            router.release(rs)
        assert all(s.in_flight == s.reserved_prefill_tokens == s.reserved_decode_tokens == 0 for s in reg.states)
        state = tuple((tuple(index._workers[w].blocks), view.snapshot(w)) for w in ids)
    finally:
        routing.read_prompt = original
    return (
        choices,
        state,
        {
            "wall_p50_ms": percentile(times, 0.5),
            "wall_p99_ms": percentile(times, 0.99),
            "cpu_p50_ms": percentile(cpu_times, 0.5),
            "cpu_p99_ms": percentile(cpu_times, 0.99),
        },
    )


def main(args):
    baseline = load_baseline(args.baseline)
    rows = []
    for workload, bodies in workloads(args.trace).items():
        # Every optimized hash key and parsed field must exactly equal the
        # old implementation, including unique/rotating/real rendered prompts.
        for payload in bodies:
            a = baseline.read_prompt(SCOPE["path"], payload)
            b = optimized.read_prompt(SCOPE["path"], payload)
            assert (a.size, a.blocks, a.max_tokens) == (b.size, b.blocks, b.max_tokens)
        for label, policy, gap in ARMS:
            for diagnostics in (False, True):
                rounds = []
                for r in range(args.rounds):
                    # Alternate order to limit CPU warm-up bias, identical
                    # payloads and releases, fresh registry/index each trial.
                    modules = (("baseline", baseline), ("optimized", optimized))
                    if r % 2:
                        modules = modules[::-1]
                    results = {}
                    prev_choices, prev_state = None, None
                    for name, module in modules:
                        choices, state, stats = drive(module, policy, gap, diagnostics, bodies, prev_choices)
                        if prev_state is not None:
                            assert state == prev_state, (workload, label, diagnostics)
                        prev_choices, prev_state = choices, state
                        results[name] = stats
                    rounds.append(results)
                row = {
                    "workload": workload,
                    "policy": label,
                    "diagnostics": diagnostics,
                    "requests_per_round": len(bodies),
                    "paired_rounds": args.rounds,
                    "exact_hash_route_ledger_lru_equivalence": True,
                    "rounds": rounds,
                }
                for name in ("baseline", "optimized"):
                    for metric in rounds[0][name]:
                        row[f"{name}_{metric}"] = statistics.median(x[name][metric] for x in rounds)
                rows.append(row)
                print(json.dumps({k: v for k, v in row.items() if k != "rounds"}), flush=True)
                args.output.write_text(json.dumps(rows, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--trace", type=Path)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    main(parser.parse_args())
