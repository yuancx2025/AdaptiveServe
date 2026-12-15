from __future__ import annotations

import pytest

from benchmarks.route_sampler import CACHE_COUNTERS, parse_metrics

ENGINE = 'engine="0",model_name="Qwen/Qwen3-8B"'
CURRENT = f"""\
# HELP vllm:num_requests_running Number of requests in model execution batches.
# TYPE vllm:num_requests_running gauge
vllm:num_requests_running{{{ENGINE}}} 16.0
# TYPE vllm:num_requests_waiting gauge
vllm:num_requests_waiting{{{ENGINE}}} 7.0
# TYPE vllm:kv_cache_usage_perc gauge
vllm:kv_cache_usage_perc{{{ENGINE}}} 0.42
vllm:request_success_total{{engine="0",finished_reason="abort",model_name="Qwen/Qwen3-8B"}} 1.0
"""


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (CURRENT, {"running": 16, "waiting": 7, "kv_usage": 0.42}),
        (
            CURRENT.replace("kv_cache_usage_perc", "gpu_cache_usage_perc"),
            {"running": 16, "waiting": 7, "kv_usage": 0.42},
        ),
        (
            "vllm:num_requests_running 3\nvllm:num_requests_waiting 0 1700000000000\n",
            {"running": 3, "waiting": 0, "kv_usage": None},
        ),
        (
            CURRENT + CURRENT.replace('engine="0"', 'engine="1"').replace("0.42", "0.9"),
            {"running": 32, "waiting": 14, "kv_usage": 0.9},
        ),
        ('mock_requests_total{outcome="started"} 4\n', {"running": None, "waiting": None, "kv_usage": None}),
    ],
    ids=["current_names", "older_kv_name", "no_labels_and_timestamp", "two_engines", "no_vllm_gauges"],
)
def test_parse_metrics(text: str, expected: dict) -> None:
    assert parse_metrics(text) == expected


def test_parse_cache_counters() -> None:
    text = f"vllm:prefix_cache_queries_total{{{ENGINE}}} 166401.0\nvllm:prefix_cache_hits_total{{{ENGINE}}} 81344.0\n"
    assert parse_metrics(text, CACHE_COUNTERS) == {"query_tokens": 166401, "hit_tokens": 81344}
