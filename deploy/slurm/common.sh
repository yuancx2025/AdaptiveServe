#!/usr/bin/env bash
# Shared helpers for AdaptiveServe Slurm jobs. Sourced by *.sbatch files,
# which are launched through submit.sh (it sets REPO_DIR and RUN_DIR).

set -euo pipefail

: "${REPO_DIR:?launch jobs with deploy/slurm/submit.sh}"
: "${RUN_DIR:?launch jobs with deploy/slurm/submit.sh}"

setup_env() {
  set -a
  # shellcheck disable=SC1091
  source "$REPO_DIR/deploy/slurm/site.env"
  set +a
  # shellcheck disable=SC1090
  source "$CONDA_SH"
  conda activate "$CONDA_ENV"
  mkdir -p "$RUN_DIR/results" "$HF_HOME"
  cd "$RUN_DIR"
  trap cleanup EXIT
}

BG_PIDS=()
REPLICA_PGIDS=()
EVENTS_DIR=""

cleanup() {
  for pid in "${BG_PIDS[@]:-}"; do
    [[ -n "$pid" ]] && kill "$pid" 2>/dev/null || true
  done
  # Signal each vLLM replica's whole process group (see start_vllm), so an
  # engine-core child cannot outlive its API server and keep GPU memory.
  for pid in "${REPLICA_PGIDS[@]:-}"; do
    [[ -n "$pid" ]] && kill -- -"$pid" 2>/dev/null || true
  done
  wait 2>/dev/null || true
  [[ -z $EVENTS_DIR ]] || rm -rf -- "$EVENTS_DIR"
  if [[ -n "${CUDA_VISIBLE_DEVICES:-}" && -n "$(gpu_apps "$CUDA_VISIBLE_DEVICES" 2>/dev/null)" ]]; then
    echo "warning: compute processes are still on the job's GPUs:" >&2
    gpu_apps "$CUDA_VISIBLE_DEVICES" >&2 || true
  fi
}

# start_vllm PORT LOGFILE [DEVICE [EXTRA_ARGS...]]: starts vLLM bound to
# loopback. DEVICE, one entry of the job's CUDA_VISIBLE_DEVICES, pins the
# replica to that GPU. EXTRA_ARGS come after VLLM_ARGS, so they win.
# The replica runs in its own session: its process group, with ID
# STARTED_PID, holds its API server and engine-core child and nothing else,
# so stop_replica and cleanup can signal the whole replica without touching
# this script. (setsid keeps the PID because a background child of a
# non-interactive shell never leads a process group; prove_placement fails if
# that ever stops being true.)
start_vllm() {
  local port=$1 log=$2 device=${3:-}
  shift $(( $# < 3 ? $# : 3 ))
  (
    if [[ -n $device ]]; then export CUDA_VISIBLE_DEVICES=$device; fi
    # shellcheck disable=SC2086  # VLLM_ARGS is a list of flags
    exec setsid vllm serve "$MODEL" --revision "$MODEL_REVISION" \
      --host 127.0.0.1 --port "$port" $VLLM_ARGS "$@"
  ) >"$log" 2>&1 &
  STARTED_PID=$!
  REPLICA_PGIDS+=("$STARTED_PID")
}

# wait_health URL TIMEOUT_SECONDS: model download + load can take minutes.
wait_health() {
  local url=$1 timeout=$2 start=$SECONDS
  until curl -fsS "$url" >/dev/null 2>&1; do
    if (( SECONDS - start > timeout )); then
      echo "timed out waiting for $url" >&2
      return 1
    fi
    sleep 5
  done
  echo "healthy after $(( SECONDS - start ))s: $url"
}

# start_gpu_sampler OUTFILE: 1 Hz GPU telemetry keyed by GPU UUID. Adds the
# SM clock and the clock-event (throttle) reasons bitmask when this nvidia-smi
# knows them (newer drivers name them clocks_event_reasons, older ones
# clocks_throttle_reasons; `nvidia-smi --help-query-gpu` decodes the bits).
# Max-Q cards are power-limited, so two busy cards can run at different clocks.
start_gpu_sampler() {
  local fields=timestamp,uuid,name,utilization.gpu,memory.used,power.draw,temperature.gpu extra
  for extra in clocks.sm,clocks_event_reasons.active clocks.sm,clocks_throttle_reasons.active; do
    if nvidia-smi --query-gpu="$extra" --format=csv >/dev/null 2>&1; then
      fields+=",$extra"
      break
    fi
  done
  if [[ $fields != *clocks.sm* ]]; then
    echo "warning: this nvidia-smi has no SM clock or clock-event fields; gpu.csv goes without them" >&2
  fi
  nvidia-smi --query-gpu="$fields" --format=csv,nounits -l 1 >"$1" &
  BG_PIDS+=($!)
}

# start_proc_sampler PID OUTFILE: 1 Hz CPU % (of one core) and RSS of a process,
# from /proc deltas (ps %cpu is a lifetime average, not the current load).
start_proc_sampler() {
  local pid=$1 out=$2
  (
    hz=$(getconf CLK_TCK)
    echo "unix_time,cpu_percent,rss_kib" >"$out"
    prev=""
    while kill -0 "$pid" 2>/dev/null; do
      # Fields 14 and 15 of /proc/PID/stat: user and system time in clock ticks.
      read -r -a f <"/proc/$pid/stat" || break
      ticks=$(( f[13] + f[14] ))
      rss=$(awk '/^VmRSS/ {print $2}' "/proc/$pid/status" 2>/dev/null || echo "")
      [[ -n "$prev" ]] && echo "$(date +%s),$(( (ticks - prev) * 100 / hz )),$rss" >>"$out"
      prev=$ticks
      sleep 1
    done
  ) &
  BG_PIDS+=($!)
}

# scrape_metrics URL OUTFILE
scrape_metrics() {
  curl -fsS "$1" >"$2" || echo "metrics scrape failed: $1" >&2
}

# prefix_cache_evidence: copies the prefix-cache counters from the start and end
# /metrics scrapes into one file (kept by sanitize.py), so the report can show
# that no run was served from the cache. Names vary across vLLM versions.
prefix_cache_evidence() {
  grep -E '^vllm:prefix_cache_(queries|hits)' vllm-metrics-start.txt vllm-metrics-end.txt \
    >vllm-metrics-prefix-cache.txt \
    || echo "no vllm:prefix_cache_* counters in /metrics; check the names for this vLLM version" >&2
}

FAILED_RUNS=()

# bench NAME BASE_URL [extra vllm bench serve args...]
# Returns nonzero if `vllm bench serve` fails, and records NAME in FAILED_RUNS.
# Under `set -e` a bare call therefore stops the job (right for the warm-up:
# a sweep after a failed warm-up measures a cold server). Sweeps call
# `bench ... || continue` to record the failure and go on.
# `vllm bench` exits 0 even when some requests fail: summarize.py checks that.
bench() {
  local name=$1 base_url=$2
  shift 2
  if ! vllm bench serve --backend openai --model "$MODEL" \
    --base-url "$base_url" --endpoint /v1/completions \
    --dataset-name random --seed "${SEED:-1}" \
    --percentile-metrics ttft,tpot,itl,e2el --metric-percentiles 50,95,99 \
    --save-result --result-dir "$RUN_DIR/results" --result-filename "$name.json" \
    "$@" 2>&1 | tee "$RUN_DIR/results/$name.log"; then
    echo "bench $name failed" >&2
    FAILED_RUNS+=("$name")
    return 1
  fi
}

# wait_bench_start: vLLM can spend minutes importing and preparing a dataset.
# Start drill timing only once its unbuffered client log marks the measured run.
wait_bench_start() {
  local name=$1 pid=$2 timeout=${3:-600} start=$SECONDS log="$RUN_DIR/results/$1.log"
  while kill -0 "$pid" 2>/dev/null; do
    if grep -Fxq 'Starting main benchmark run...' "$log" 2>/dev/null; then
      return 0
    fi
    if (( SECONDS - start >= timeout )); then
      echo "$name: benchmark did not start within ${timeout}s" >&2
      return 1
    fi
    sleep 0.1
  done
  echo "$name: benchmark exited before traffic started" >&2
  return 1
}

# finish: call last. If any run failed, lists them in failed-runs.json (kept
# by sanitize.py; outside results/ so summarize.py does not read it as a run)
# and exits 1, so the Slurm job shows FAILED rather than COMPLETED.
finish() {
  if (( ${#FAILED_RUNS[@]} )); then
    python -c 'import json, sys; print(json.dumps({"failed_runs": sys.argv[1:]}))' "${FAILED_RUNS[@]}" \
      >"$RUN_DIR/failed-runs.json"
    echo "failed runs: ${FAILED_RUNS[*]} (see failed-runs.json)" >&2
    exit 1
  fi
  echo "done: $RUN_DIR"
}

write_manifest() {
  python "$REPO_DIR/benchmarks/manifest.py" --run-dir "$RUN_DIR" "$@"
}

# --- Week 2: two replicas, a gateway restarted per condition, routing evidence

# mark EVENT [DETAIL]: one line in events.csv, the job's timeline (kept by
# sanitize.py). Route samples and drill timelines are read against it.
mark() {
  [[ -f "$RUN_DIR/events.csv" ]] || echo "unix_time,event,detail" >"$RUN_DIR/events.csv"
  echo "$(date +%s.%3N),$1,${2:-}" >>"$RUN_DIR/events.csv"
}

# gpu_apps [DEVICES]: compute processes as "pid, gpu_uuid, MiB" lines, on the
# given devices (comma-separated, as in CUDA_VISIBLE_DEVICES) or on all.
gpu_apps() {
  local args=(--query-compute-apps=pid,gpu_uuid,used_memory --format=csv,noheader,nounits)
  if [[ -n ${1:-} ]]; then args+=(-i "$1"); fi
  nvidia-smi "${args[@]}"
}

# events_dir: sets EVENTS_DIR, a new directory for the sockets on which the
# replicas publish their cache events. mktemp makes it private to this user,
# because the events contain prompts. It is not in RUN_DIR, because the path of
# a socket can have only about 100 bytes. cleanup removes it.
events_dir() {
  EVENTS_DIR=$(mktemp -d /tmp/kv.XXXXXXXX)
}

# kv_events_config REPLICA: the value of vLLM's --kv-events-config. The buffer
# is ten times vLLM's default. A gateway that restarts can only learn about
# blocks whose events are still in it, and the most used prefixes are the
# oldest. Full, it takes about 90 to 400 MB of memory per replica.
#   start_vllm "$PORT_A" a.log "$GPU_A" --kv-events-config "$(kv_events_config replica-a)"
kv_events_config() {
  local socket="ipc://${EVENTS_DIR:?call events_dir first}/$1"
  printf '{"enable_kv_cache_events": true, "publisher": "zmq", "endpoint": "%s.pub", "replay_endpoint": "%s.rep", "buffer_steps": 100000}' \
    "$socket" "$socket"
}

# worker_events REPLICA: the same two addresses for the gateway.
#   start_gateway ... --index-feed events --worker-events "$(worker_events replica-a)"
worker_events() {
  local socket="ipc://${EVENTS_DIR:?call events_dir first}/$1"
  echo "$1=$socket.pub,$socket.rep"
}

# job_ports: sets GW_PORT, PORT_A and PORT_B from the Slurm job ID, or from
# this shell's PID when there is no Slurm job. Every job on a node shares
# loopback, so fixed ports collide. The range stays below
# 32768, where Linux takes ports for outgoing connections. Fails if one of
# the ports already has a listener.
job_ports() {
  local base=$(( 20000 + ${SLURM_JOB_ID:-$$} % 1200 * 10 )) p
  GW_PORT=$base PORT_A=$(( base + 1 )) PORT_B=$(( base + 2 ))
  for p in "$GW_PORT" "$PORT_A" "$PORT_B"; do
    if [[ $(ss -ltn "sport = :$p") == *LISTEN* ]]; then
      echo "port $p is already in use on this node" >&2
      return 1
    fi
  done
}

# job_gpus: sets JOB_GPUS from the job's own CUDA_VISIBLE_DEVICES (Slurm may
# renumber devices or list UUIDs, so never assume 0,1) and records what the job
# sees in gpu-topology.txt. Fails unless two GPUs are visible and idle.
job_gpus() {
  IFS=, read -r -a JOB_GPUS <<<"${CUDA_VISIBLE_DEVICES:?no GPUs visible to the job}"
  { echo "CUDA_VISIBLE_DEVICES=$CUDA_VISIBLE_DEVICES"; nvidia-smi -L; nvidia-smi topo -m; } >gpu-topology.txt
  if (( ${#JOB_GPUS[@]} < 2 )); then
    echo "need 2 GPUs, got ${#JOB_GPUS[@]}: submit with GRES=\$GPU_GRES_2" >&2
    return 1
  fi
  if [[ -n $(gpu_apps "$CUDA_VISIBLE_DEVICES") ]]; then
    echo "the job's GPUs already run compute processes:" >&2
    gpu_apps "$CUDA_VISIBLE_DEVICES" >&2
    return 1
  fi
}

# check_replica URL: /v1/models and one short generation, straight to a replica.
check_replica() {
  local out
  curl -fsS "$1/v1/models" >/dev/null
  out=$(curl -fsS "$1/v1/completions" -H 'Content-Type: application/json' \
    -d "{\"model\": \"$MODEL\", \"prompt\": \"Hello\", \"max_tokens\": 8}")
  [[ $out == *'"choices"'* ]] || { echo "no completion from $1" >&2; return 1; }
  echo "replica answers directly: $1"
}

# prove_placement OUTFILE WORKER=PGID...: the GPU each replica's engine really
# runs on, in placement.csv. nvidia-smi lists the engine-core process, a child
# of the API server, so the match is by process group. Fails unless each
# worker is on exactly one GPU and no two workers share one.
prove_placement() {
  local out=$1 spec pid uuid mem
  shift
  echo "worker,gpu_uuid,used_memory_mib" >"$out"
  while IFS=', ' read -r pid uuid mem; do
    for spec in "$@"; do
      if [[ $(ps -o pgid= -p "$pid" | tr -d ' ') == "${spec#*=}" ]]; then
        echo "${spec%%=*},$uuid,$mem" >>"$out"
      fi
    done
  done < <(gpu_apps)
  if ! awk -F, -v n=$# '
      NR > 1 {
        if (!(($1 FS $2) in pair)) { pair[$1 FS $2]; pairs++ }
        if (!($1 in worker)) { worker[$1]; workers++ }
        if (!($2 in gpu)) { gpu[$2]; gpus++ }
      }
      END { exit !(pairs == n && workers == n && gpus == n) }' "$out"; then
    echo "placement not proven: want $# workers on $# different GPUs, one GPU each:" >&2
    cat "$out" >&2
    return 1
  fi
  cat "$out"
}

# kv_capacity OUTFILE WORKER=LOGFILE...: the KV-cache size each engine logged
# at startup, in kv-capacity.csv. Identical GPUs with identical flags must
# report the same size; a smaller one means that GPU had less free memory.
kv_capacity() {
  local out=$1 spec tokens sizes
  shift
  echo "worker,kv_cache_tokens" >"$out"
  for spec in "$@"; do
    tokens=$(grep -oE 'GPU KV cache size: [0-9,]+' "${spec#*=}" | tail -n 1 | tr -dc 0-9 || true)
    echo "${spec%%=*},$tokens" >>"$out"
  done
  sizes=$(tail -n +2 "$out" | cut -d, -f2 | sort -u)
  if [[ -z $sizes || $sizes == *$'\n'* ]]; then
    echo "KV-cache sizes missing or different (check the log wording for this vLLM version):" >&2
    cat "$out" >&2
    return 1
  fi
  cat "$out"
}

# stop_replica PGID GPU_UUID [SIGNAL]: signals a replica's whole process group
# (default TERM, a clean shutdown; the kill drill sends KILL, like a crash) and
# waits until nothing is left in the group and its GPU runs no compute
# process. Escalates to KILL after 60 s; fails after 90 s.
stop_replica() {
  local pgid=$1 uuid=$2 sig=${3:-TERM} start=$SECONDS
  kill -s "$sig" -- -"$pgid" 2>/dev/null || true
  while pgrep -g "$pgid" >/dev/null || [[ $(gpu_apps) == *"$uuid"* ]]; do
    if (( SECONDS - start > 90 )); then
      echo "replica $pgid still running 90 s after SIG$sig" >&2
      return 1
    elif (( SECONDS - start > 60 )); then
      kill -s KILL -- -"$pgid" 2>/dev/null || true
    fi
    sleep 0.2
  done
  echo "replica $pgid gone, GPU memory freed, $(( SECONDS - start )) s after SIG$sig"
}

# start_gateway NAME ARGS...: the gateway on GW_PORT with ARGS (--worker,
# --policy, ...). The jobs restart it per condition and round, so each segment
# has its own gateway-NAME.log and gateway-cpu-NAME.csv. Returns once /readyz
# reports a worker up.
start_gateway() {
  local name=$1
  shift
  mark gateway_start "$name"
  # PYTHONPATH makes `-m gateway` importable from the run directory.
  PYTHONPATH="$REPO_DIR" "$GATEWAY_PYTHON" -m gateway --listen "127.0.0.1:$GW_PORT" "$@" 2>"gateway-$name.log" &
  GW_PID=$!
  BG_PIDS+=($GW_PID)
  start_proc_sampler "$GW_PID" "gateway-cpu-$name.csv"
  wait_health "$GW/readyz" 60
}

# stop_gateway: stops the running gateway; its CPU sampler stops with it.
stop_gateway() {
  kill "$GW_PID" 2>/dev/null || true
  wait "$GW_PID" 2>/dev/null || true
  mark gateway_stop
}

# warm_gateway NAME: a short uncounted warm-up after each gateway start
# (first connections; under either policy it reaches both replicas).
warm_gateway() {
  bench "warmup_$1" "$GW" --random-input-len 256 --random-output-len 32 --num-prompts 10 --max-concurrency 1
}

# start_route_sampler OUTFILE: for the whole job, 1 Hz gateway in-flight
# counts next to each replica's running, waiting and KV-usage gauges.
start_route_sampler() {
  python "$REPO_DIR/benchmarks/route_sampler.py" sample --gateway "$GW" --out "$1" 2>route-sampler.log &
  BG_PIDS+=($!)
}

# start_prometheus: for the whole job, records the metrics of the gateway and
# both replicas once a second into $RUN_DIR/prometheus. Open it later with `make
# observe-run`. Without PROMETHEUS_BIN (site.env) the job runs as before. The
# recording is an extra, so a Prometheus that does not start never stops the job.
# Job names, `worker` and the dropped label are those of
# deploy/compose/prometheus/prometheus.yml, because the dashboard is the same.
start_prometheus() {
  if [[ -z ${PROMETHEUS_BIN:-} ]]; then
    echo "PROMETHEUS_BIN is not set: no Prometheus recording"
    return 0
  fi
  local port pid tries
  # job_ports uses the first three of the job's ten ports.
  for (( port = GW_PORT + 3; port < GW_PORT + 9; port++ )); do
    [[ $(ss -ltn "sport = :$port") == *LISTEN* ]] || break
  done
  cat >prometheus.yml <<YAML
global: {scrape_interval: 1s, scrape_timeout: 1s}
scrape_configs:
  - job_name: gateway
    static_configs:
      - targets: ["127.0.0.1:$GW_PORT"]
  - job_name: vllm
    static_configs:
      - targets: ["127.0.0.1:$PORT_A"]
        labels: {worker: replica-a}
      - targets: ["127.0.0.1:$PORT_B"]
        labels: {worker: replica-b}
    metric_relabel_configs:
      - {action: labeldrop, regex: model_name}  # the model's full path
YAML
  "$PROMETHEUS_BIN" --config.file=prometheus.yml --storage.tsdb.path="$RUN_DIR/prometheus" \
    --web.listen-address="127.0.0.1:$port" >prometheus.log 2>&1 &
  pid=$!
  BG_PIDS+=("$pid")
  for (( tries = 0; tries < 20; tries++ )); do
    kill -0 "$pid" 2>/dev/null || break
    if curl -fsS "http://127.0.0.1:$port/-/ready" >/dev/null 2>&1; then
      echo "Prometheus records this job (port $port)"
      return 0
    fi
    sleep 0.5
  done
  echo "warning: Prometheus did not start, so there may be no recording: see prometheus.log" >&2
}

# route_snapshot NAME: /debug/workers into routes/NAME.json once nothing is in
# flight. Fails if the gateway does not answer, or if requests are still in
# flight after 10 s (the snapshot is written then too).
route_snapshot() {
  python "$REPO_DIR/benchmarks/route_sampler.py" snapshot --gateway "$GW" --wait-idle 10 --out "routes/$1.json"
}

# routed_bench NAME [vllm bench serve args...]: one measured run through the
# gateway, between two route snapshots (checked by summarize.py --routes),
# with its start and end in events.csv. A failure is recorded like bench().
routed_bench() {
  local name=$1 rc=0
  shift
  route_snapshot "$name-before" || rc=1
  mark run_start "$name"
  bench "$name" "$GW" "$@" || rc=1
  mark run_end "$name"
  route_snapshot "$name-after" || rc=1
  if (( rc )) && [[ " ${FAILED_RUNS[*]:-} " != *" $name "* ]]; then
    FAILED_RUNS+=("$name")
  fi
  return "$rc"
}

# routing_check NAME N WORKER...: N streaming requests through the gateway, one
# at a time. Each must end with [DONE], each WORKER must serve at least one
# (X-Worker-ID, recorded in routing-check.csv), and nothing may be left in
# flight afterwards (routes/NAME-after.json).
routing_check() {
  local name=$1 n=$2 i worker
  shift 2
  [[ -f routing-check.csv ]] || echo "check,request,worker" >routing-check.csv
  route_snapshot "$name-before"
  for (( i = 1; i <= n; i++ )); do
    curl -fsSN -D headers.tmp -o body.tmp "$GW/v1/completions" -H 'Content-Type: application/json' \
      -d "{\"model\": \"$MODEL\", \"prompt\": \"Hello\", \"max_tokens\": 16, \"stream\": true}"
    if ! grep -q '^data: \[DONE\]' body.tmp; then
      echo "$name: stream $i did not end with [DONE]" >&2
      return 1
    fi
    worker=$(tr -d '\r' <headers.tmp | awk -F': ' 'tolower($1) == "x-worker-id" { print $2 }')
    echo "$name,$i,$worker" >>routing-check.csv
  done
  rm -f headers.tmp body.tmp
  route_snapshot "$name-after"
  for worker in "$@"; do
    if ! grep -q "^$name,[0-9]*,$worker\$" routing-check.csv; then
      echo "$name: $worker served none of the $n requests" >&2
      return 1
    fi
  done
  echo "$name: $n streams complete, served by: $*"
}

# Hold a decoding stream open, then prove least-request chooses the other
# replica twice. The first short request moves the tie-break back to the
# busy replica, so the second pick distinguishes least-request from RR.
check_idle_replica() {
  "$GATEWAY_PYTHON" - "$GW" "$MODEL" "$1" "$2" <<'PYTHON'
import csv
import sys
import time

import httpx

gateway, model, busy, idle = sys.argv[1:]
params = {"model": model, "prompt": "Hello", "ignore_eos": True}
with httpx.Client(base_url=gateway, timeout=10, trust_env=False) as client:
    with client.stream("POST", "/v1/completions", json={**params, "max_tokens": 2000, "stream": True}) as held:
        held.raise_for_status()
        lines = held.iter_lines()
        if not next(lines, "").startswith("data: {") or held.headers.get("x-worker-id") != busy:
            raise SystemExit("the first stream did not start decoding on the expected replica")
        for request in (1, 2):
            deadline = time.monotonic() + 5
            while True:
                snapshot = client.get("/debug/workers").raise_for_status().json()
                in_flight = {w["id"]: w["in_flight"] for w in snapshot["workers"]}
                if in_flight == {busy: 1, idle: 0}:
                    break
                if in_flight.get(busy) != 1 or time.monotonic() >= deadline:
                    raise SystemExit(f"expected just {busy} busy before request {request}: {in_flight}")
                time.sleep(0.05)
            reply = client.post("/v1/completions", json={**params, "max_tokens": 2}).raise_for_status()
            if reply.headers.get("x-worker-id") != idle:
                raise SystemExit(f"least-request did not select idle worker {idle}")

with open("routing-check.csv", "a", newline="") as f:
    csv.writer(f).writerows(
        ("bringup-least-request-busy", number, worker) for number, worker in enumerate((busy, idle, idle), 1)
    )
PYTHON
  route_snapshot bringup-least-request-busy-after
}

# bringup_replicas: the Week 2 bring-up, before any measured run.
#   1. Two GPUs, recorded (gpu-topology.txt) and idle.
#   2. One TP=1 replica per GPU, each checked directly.
#   3. Placement proven (placement.csv); equal KV capacity (kv-capacity.csv).
#   4. The gateway in front of both, checked under each policy
#      (routing-check.csv, routes/bringup-*).
# Sets GW, A and B (URLs), DEV_A and DEV_B (devices), PG_A and PG_B (process
# groups), UUID_A and UUID_B (GPUs), and starts the GPU and route samplers and
# Prometheus.
bringup_replicas() {
  GATEWAY_PYTHON=${GATEWAY_PYTHON:-python}
  "$GATEWAY_PYTHON" -c 'import httpx, uvicorn' \
    || { echo "$GATEWAY_PYTHON lacks uvicorn/httpx; see GATEWAY_PYTHON in site.env.example" >&2; return 1; }
  job_ports
  job_gpus
  GW=http://127.0.0.1:$GW_PORT A=http://127.0.0.1:$PORT_A B=http://127.0.0.1:$PORT_B
  DEV_A=${JOB_GPUS[0]} DEV_B=${JOB_GPUS[1]}
  start_gpu_sampler gpu.csv
  mark replica_start replica-a
  start_vllm "$PORT_A" vllm-a.log "$DEV_A"
  PG_A=$STARTED_PID
  mark replica_start replica-b
  start_vllm "$PORT_B" vllm-b.log "$DEV_B"
  PG_B=$STARTED_PID
  wait_health "$A/health" 1800
  mark replica_healthy replica-a
  wait_health "$B/health" 1800
  mark replica_healthy replica-b
  check_replica "$A"
  check_replica "$B"
  prove_placement placement.csv replica-a="$PG_A" replica-b="$PG_B"
  UUID_A=$(awk -F, '$1 == "replica-a" { print $2 }' placement.csv)
  UUID_B=$(awk -F, '$1 == "replica-b" { print $2 }' placement.csv)
  kv_capacity kv-capacity.csv replica-a=vllm-a.log replica-b=vllm-b.log
  scrape_metrics "$A/metrics" vllm-metrics-start-a.txt
  scrape_metrics "$B/metrics" vllm-metrics-start-b.txt
  start_route_sampler route-samples.csv
  start_prometheus
  local policy
  for policy in round-robin least-request; do
    start_gateway "bringup-$policy" --worker replica-a="$A" --worker replica-b="$B" --policy "$policy"
    routing_check "bringup-$policy" 4 replica-a replica-b
    if [[ $policy == round-robin ]]; then
      if [[ $(awk -F, '$1 == "bringup-round-robin" {print $3}' routing-check.csv) != $'replica-a\nreplica-b\nreplica-a\nreplica-b' ]]; then
        echo "round robin did not alternate replicas" >&2
        return 1
      fi
    else
      check_idle_replica replica-a replica-b
    fi
    stop_gateway
  done
}

# --- Week 3: prefix caches that start every run empty

# reset_caches URL...: empties each replica's prefix cache. The endpoint exists
# only with VLLM_SERVER_DEV_MODE=1, which is acceptable here because replicas
# listen on loopback. vLLM refuses while requests are running, so this retries
# for 30 s. It fails rather than let a run start with a warm cache.
reset_caches() {
  local url reply start=$SECONDS
  for url in "$@"; do
    until reply=$(curl -fsS -X POST "$url/reset_prefix_cache") && [[ ${reply//[[:space:]]/} == '{"success":true}' ]]; do
      if (( SECONDS - start > 30 )); then
        echo "could not empty the prefix cache of $url: ${reply:-no answer}" >&2
        return 1
      fi
      sleep 1
    done
  done
}

# prefix_check: one long prompt four times through a prefix-aware gateway. All
# four must reach the same worker, and that worker's vLLM must count cache
# hits. Proves that caching is on and that the gateway follows it.
prefix_check() {
  local name=${1:-bringup-prefix-aware} prompt i worker first=""
  prompt=$(printf 'The same long beginning, sent again and again. %.0s' {1..200})
  route_snapshot "$name-before"
  for i in 1 2 3 4; do
    worker=$(curl -fsS -D - -o /dev/null "$GW/v1/completions" -H 'Content-Type: application/json' \
      -d "{\"model\": \"$MODEL\", \"prompt\": \"$prompt\", \"max_tokens\": 4}" \
      | tr -d '\r' | awk -F': ' 'tolower($1) == "x-worker-id" { print $2 }')
    echo "$name,$i,$worker" >>routing-check.csv
    first=${first:-$worker}
    if [[ -z $worker || $worker != "$first" ]]; then
      echo "$name: request $i went to '$worker', the first to '$first'" >&2
      return 1
    fi
  done
  route_snapshot "$name-after"
  python - "routes/$name-before.json" "routes/$name-after.json" "$first" <<'PYTHON'
import json
import sys

before, after = ({w["id"]: w for w in json.load(open(p))["workers"]}[sys.argv[3]] for p in sys.argv[1:3])
hits, queries = (after["engine_cache"][k] - before["engine_cache"][k] for k in ("hit_tokens", "query_tokens"))
if not hits:
    raise SystemExit("vLLM counted no prefix-cache hits: is prefix caching on?")
matched, sent = (after["prefix"][k] - before["prefix"][k] for k in ("matched_bytes", "prompt_bytes"))
print(f"prefix check: {sys.argv[3]}, predicted {matched / sent:.1%} cached, vLLM counted {hits / queries:.1%}")
PYTHON
}

# workload_shape NAME: "PREFIXES ZIPF SEED_OFFSET"
workload_shape() {
  case $1 in
    P1) echo "20 0 100" ;;
    P2) echo "80 0 200" ;;
    P3) echo "80 1.1 300" ;;
    *) echo "unknown workload $1" >&2; return 1 ;;
  esac
}

# policy_order ROUND: POLICIES, rotated so that each goes first in turn.
policy_order() {
  local list i
  read -r -a list <<<"$POLICIES"
  for (( i = 0; i < ${#list[@]}; i++ )); do
    echo "${list[(i + $1 - 1) % ${#list[@]}]}"
  done
}

# prefix_gateway NAME POLICY INDEX_BYTES
prefix_gateway() {
  local name=$1 policy=$2 index_bytes=$3
  shift 3
  start_gateway "$name" --worker replica-a="$A" --worker replica-b="$B" --policy "$policy" \
    --prefix-index-bytes "$index_bytes" --affinity-load-gap "$LOAD_GAP" "$@"
}

# --- Week 4: the work ledger and cost-aware routing

# w4_gateway NAME POLICY INDEX_BYTES BYTES_PER_TOKEN [gateway args...]: a gateway
# with Week 4's cost model (COST_ALPHA, COST_PREFILL_MS and COST_DECODE_MS).
w4_gateway() {
  prefix_gateway "$1" "$2" "$3" --cost-bytes-per-token "$4" \
    --cost-queue-weight "$COST_ALPHA" --cost-prefill-ms-per-token "$COST_PREFILL_MS" \
    --cost-decode-ms-per-token "$COST_DECODE_MS" --cost-default-output-tokens 256 "${@:5}"
}

# assert_ledger_zero SNAPSHOT: no request and no work is reserved on any worker.
assert_ledger_zero() {
  python - "$1" <<'PY'
import json, sys
for worker in json.load(open(sys.argv[1]))["workers"]:
    assert worker["in_flight"] == worker["reserved_prefill_tokens"] == worker["reserved_decode_tokens"] == 0, worker["id"]
PY
}
