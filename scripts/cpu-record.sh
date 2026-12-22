#!/usr/bin/env bash
# Record one run for benchmarks/index_replay.py on two real vLLM engines on the
# CPU (scripts/cpu-vllm.sh): which prompt went where, what vLLM reused, and
# every cache event. The gateway routes on its guesses (V0, cost-aware), and
# V2 and V3 watch. Cache behaviour is vLLM's own; its timing is a CPU's.
#
#   VLLM_BIN=.../bin/vllm CPU_MODEL=.../qwen3 scripts/cpu-record.sh OUT_DIR WORKLOAD RATE REQUESTS SEED [WORKLOAD_ARGS...]
#
# WORKLOAD is P2, B8, U30 or X (benchmarks/trace_workloads.py). With
# RESTART_GATEWAY_AFTER=SECONDS the gateway is killed and started again that long
# after the client started, with the engines' caches kept. RESTART_ENGINE_AFTER
# does the same to engine b, which comes back empty. OUT_DIR gets
# workload.jsonl, trace.jsonl, frames.jsonl, gateway.log and manifest.json. They
# contain prompts: keep them in runs/.
set -euo pipefail

OUT=${1:?usage: cpu-record.sh OUT_DIR WORKLOAD RATE REQUESTS SEED [WORKLOAD_ARGS...]}
WORKLOAD=${2:?missing WORKLOAD} RATE=${3:?missing RATE} REQUESTS=${4:?missing REQUESTS} SEED=${5:?missing SEED}
shift 5
: "${VLLM_BIN:?set VLLM_BIN to the vllm command of a CPU install}"
: "${CPU_MODEL:?set CPU_MODEL to a directory with config.json and tokenizer.json}"
BLOCKS=${BLOCKS:-3000}                    # per engine, of 64 tokens: the cluster's size
INDEX_BYTES=${INDEX_BYTES:-1392000}       # V0's size: 3000 x 64 tokens x 7.25 bytes, measured on this text
BYTES_PER_TOKEN=${BYTES_PER_TOKEN:-7.25}
PY=${PYTHON:-.venv/bin/python}
VLLM_PY=$(dirname "$VLLM_BIN")/python     # has transformers, for the workloads

mkdir -p "$OUT"
for f in workload.jsonl trace.jsonl frames.jsonl gateway.log; do
  [[ ! -e $OUT/$f ]] || { echo "$OUT/$f exists already" >&2; exit 1; }
done
SOCKETS=$(mktemp -d /tmp/kv.XXXXXX)       # private: events contain prompts
PIDS=()
cleanup() {
  for pid in "${PIDS[@]:-}"; do [[ -z $pid ]] || kill "$pid" 2>/dev/null || true; done
  for pid in "${PIDS[@]:-}"; do
    for _ in $(seq 60); do kill -0 "$pid" 2>/dev/null || break; sleep 0.25; done
    kill -9 "$pid" 2>/dev/null || true
  done
  cp "$SOCKETS"/*.log "$OUT/" 2>/dev/null || true
  rm -rf -- "$SOCKETS"
}
trap cleanup EXIT

free_port() { "$PY" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])'; }
wait_for() {
  for _ in $(seq 240); do curl -fsS "$1" >/dev/null 2>&1 && return; sleep 0.5; done
  echo "$1 never answered" >&2
  return 1
}

PYTHONDONTWRITEBYTECODE=1 HF_HUB_OFFLINE=1 "$VLLM_PY" -m benchmarks.trace_workloads "$WORKLOAD" --tokenizer "$CPU_MODEL" \
  --requests "$REQUESTS" --rate "$RATE" --seed "$SEED" --out "$OUT/workload.jsonl" "$@"

A=$(free_port) B=$(free_port) GW=$(free_port)
PIDS+=("$(scripts/cpu-vllm.sh "$SOCKETS" a "$A" "$BLOCKS")")
ENGINE_B=$(scripts/cpu-vllm.sh "$SOCKETS" b "$B" "$BLOCKS")
PIDS+=("$ENGINE_B")
wait_for "http://127.0.0.1:$A/health"
wait_for "http://127.0.0.1:$B/health"

events() { echo "$1=ipc://$SOCKETS/$1.pub,ipc://$SOCKETS/$1.rep"; }
nohup "$PY" -m benchmarks.event_recorder --worker "$(events a)" --worker "$(events b)" \
  --out "$OUT/frames.jsonl" >"$OUT/recorder.txt" 2>&1 &
RECORDER=$!
PIDS+=("$RECORDER")

start_gateway() {
  nohup "$PY" -m gateway --listen "127.0.0.1:$GW" --worker "a=http://127.0.0.1:$A" --worker "b=http://127.0.0.1:$B" \
    --policy cost-aware --cost-queue-weight 0.1 --cost-bytes-per-token "$BYTES_PER_TOKEN" \
    --prefix-index-bytes "$INDEX_BYTES" --index-shadow events/none --index-shadow events/in-flight \
    --worker-events "$(events a)" --worker-events "$(events b)" --index-tokenizer "$CPU_MODEL/tokenizer.json" \
    2>>"$OUT/gateway.log" >/dev/null &
  GATEWAY=$!
  PIDS+=("$GATEWAY")
  wait_for "http://127.0.0.1:$GW/readyz"
}
start_gateway

"$PY" -m benchmarks.trace_client --base-url "http://127.0.0.1:$GW" --model tiny \
  --workload "$OUT/workload.jsonl" --out "$OUT/trace.jsonl" | tee "$OUT/client.txt" &
CLIENT=$!
if [[ -n ${RESTART_GATEWAY_AFTER:-} ]]; then
  sleep "$RESTART_GATEWAY_AFTER"
  kill -9 "$GATEWAY"
  wait "$GATEWAY" 2>/dev/null || true
  start_gateway
fi
if [[ -n ${RESTART_ENGINE_AFTER:-} ]]; then
  sleep "$RESTART_ENGINE_AFTER"
  # The API server and its engine process: a crash takes both.
  pkill -9 -P "$ENGINE_B" || true
  kill -9 "$ENGINE_B" || true
  mv "$SOCKETS/b.log" "$SOCKETS/b-before.log"
  ENGINE_B=$(scripts/cpu-vllm.sh "$SOCKETS" b "$B" "$BLOCKS")
  PIDS+=("$ENGINE_B")
fi
wait "$CLIENT" || echo "the client exited with $?" >&2
curl -fsS "http://127.0.0.1:$GW/debug/workers" >"$OUT/workers.json"
# vLLM's own totals, to check the per-request numbers against.
curl -fsS "http://127.0.0.1:$A/metrics" | grep -E '^vllm:prefix_cache_(queries|hits)_total' >"$OUT/a.metrics" || true
curl -fsS "http://127.0.0.1:$B/metrics" | grep -E '^vllm:prefix_cache_(queries|hits)_total' >"$OUT/b.metrics" || true
sleep 1.5   # the last batches, and one check that nothing is missing
kill -TERM "$RECORDER"
wait "$RECORDER" && RECORDING=complete || RECORDING=incomplete
cat "$OUT/recorder.txt"

"$PY" - "$OUT/manifest.json" <<PYEOF
import json, platform, subprocess, sys
git = lambda *a: subprocess.run(["git", *a], capture_output=True, text=True).stdout.strip()
json.dump({
    "what": "real vLLM 0.34.0 cache, CPU timing",
    "engine": subprocess.run(["$VLLM_BIN", "--version"], capture_output=True, text=True).stdout.strip().splitlines()[-1:],
    "model": "Qwen3, one layer, random weights", "tokenizer": "Qwen3-8B", "engines": 2, "blocks_per_engine": $BLOCKS, "block_tokens": 64,
    "workload": "$WORKLOAD", "workload_args": "$*".split(), "rate": $RATE, "requests": $REQUESTS, "seed": $SEED,
    "gateway": {"policy": "cost-aware", "queue_weight": 0.1, "prefix_index_bytes": $INDEX_BYTES, "bytes_per_token": $BYTES_PER_TOKEN},
    "gateway_restarted_after_s": ${RESTART_GATEWAY_AFTER:-None}, "engine_b_restarted_after_s": ${RESTART_ENGINE_AFTER:-None},
    "event_buffer": ${KV_BUFFER_STEPS:-100000}, "events": "$RECORDING",
    "machine": platform.platform(), "python": platform.python_version(),
    "commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain")),
}, open(sys.argv[1], "w"), indent=1)
PYEOF
