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

# bench NAME BASE_URL [extra vllm bench serve args...]
bench() {
  local name=$1 base_url=$2
  shift 2
  vllm bench serve --backend openai --model "$MODEL" \
    --base-url "$base_url" --endpoint /v1/completions \
    --dataset-name random --seed "${SEED:-1}" \
    --percentile-metrics ttft,tpot,itl,e2el --metric-percentiles 50,95,99 \
    --save-result --result-dir "$RUN_DIR/results" --result-filename "$name.json" \
    "$@" 2>&1 | tee "$RUN_DIR/results/$name.log" \
    || echo "bench $name failed; continuing with the rest of the sweep" >&2
}

write_manifest() {
  python "$REPO_DIR/benchmarks/manifest.py" --run-dir "$RUN_DIR" "$@"
}
