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

cleanup() {
  for pid in "${BG_PIDS[@]:-}"; do
    [[ -n "$pid" ]] && kill "$pid" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}

# start_vllm PORT LOGFILE: starts vLLM bound to loopback.
start_vllm() {
  local port=$1 log=$2
  # shellcheck disable=SC2086
  vllm serve "$MODEL" --revision "$MODEL_REVISION" \
    --host 127.0.0.1 --port "$port" $VLLM_ARGS >"$log" 2>&1 &
  BG_PIDS+=($!)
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

# start_gpu_sampler OUTFILE: 1 Hz GPU telemetry keyed by GPU UUID.
start_gpu_sampler() {
  nvidia-smi --query-gpu=timestamp,uuid,name,utilization.gpu,memory.used,power.draw,temperature.gpu \
    --format=csv,nounits -l 1 >"$1" &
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
