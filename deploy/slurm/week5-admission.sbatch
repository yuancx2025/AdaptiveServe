#!/usr/bin/env bash
#SBATCH --job-name=as-w5-admission
#SBATCH --nodes=1
#SBATCH --cpus-per-task=16
#SBATCH --mem=128G
#SBATCH --time=02:00:00
#SBATCH --output=slurm-%j.out
#
# Week 5: a limit on the requests in flight, and a dead replica
# (docs/plans/week5-admission-control.md). Two replicas, cost-aware routing with
# Week 4's frozen settings. Every submission starts with the same bring-up, which
# proves on the real engines that the limit holds.
#
#   BRINGUP_ONLY=1 GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week5-admission.sbatch w5-bringup
#   DRILLS_ONLY=1  GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week5-admission.sbatch w5-drills
#   GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week5-admission.sbatch w5-main
#
# w5-main: the same prompts at the same times, with the limit off and on. The
# predictions are in docs/reports/05-preregistered-predictions.md. The cells
# below are those of benchmarks/week5_predict.py (a test compares them).

source "$REPO_DIR/deploy/slurm/common.sh"
setup_env

CELLS=${CELLS:-"P2:24:3 P4:6:3 P2:13:1"}  # workload:requests per second:rounds
LIMITS=${LIMITS:-"off on"}
MAX_IN_FLIGHT=${MAX_IN_FLIGHT:-18}
# Seconds of traffic. Without a limit P4's backlog grows by about one request per
# second, so much longer runs would hit the gateway's 60 s idle timer.
DURATION_P2=${DURATION_P2:-120}
DURATION_P4=${DURATION_P4:-150}
WARMUP_SECONDS=${WARMUP_SECONDS:-30}  # fixed with the predictions
BASE_SEED=${SEED:-1}
POLICY=cost-aware LOAD_GAP=8
PREFIX_LEN=3072 SUFFIX_LEN=192 OUTPUT_LEN=64
COST_ALPHA=${COST_ALPHA:-0.1} COST_PREFILL_MS=0.07256 COST_DECODE_MS=1.27
TTFT_SLO_MS=1000 TPOT_SLO_MS=40
KILL_AFTER=${KILL_AFTER:-20}  # seconds of traffic before replica-b is killed
VLLM_ARGS="$VLLM_ARGS --enable-prefix-caching"
export VLLM_SERVER_DEV_MODE=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
TOKENIZER="$HF_HOME/hub/models--${MODEL//\//--}/snapshots/$MODEL_REVISION"

# Check the settings before starting engines.
for CELL in $CELLS; do
  [[ $CELL =~ ^P[24]:[1-9][0-9]*:[1-9][0-9]*$ ]] || { echo "bad cell: $CELL" >&2; exit 1; }
done
for LIMIT in $LIMITS; do
  [[ $LIMIT == on || $LIMIT == off ]] || { echo "LIMITS takes on and off, not $LIMIT" >&2; exit 1; }
done
[[ $MAX_IN_FLIGHT =~ ^[1-9][0-9]*$ ]]
[[ -r "$TOKENIZER/tokenizer.json" ]]

# make_workload WORKLOAD ROUND REQUESTS: sets RUN_SEED, DATASET, BYTES_PER_TOKEN
# and INDEX_BYTES, as in Week 4. One call serves both arms of a round, so they get
# the same prompts, and the same seed gives them the same arrival times.
make_workload() {
  local w=$1 round=$2 requests=$3 prefixes=0 zipf=0 offset=400 stats
  if [[ $w == P4 ]]; then
    RUN_SEED=$(( BASE_SEED + round * 1000 + offset ))
    stats=workload-P4-r$round
    python "$REPO_DIR/benchmarks/random_workload_stats.py" --tokenizer "$TOKENIZER" --requests "$requests" \
      --seed "$RUN_SEED" --out "$stats.json" >"$stats.log"
    BYTES_PER_TOKEN=$(python -c 'import json,sys; print(round(json.load(open(sys.argv[1]))["bytes_per_token"], 3))' "$stats.json")
    DATASET=(--dataset-name random --random-input-len 2048 --random-output-len 256 --random-range-ratio 0.75 --random-prefix-len 0)
  else
    read -r prefixes zipf offset <<<"$(workload_shape "$w")"
    RUN_SEED=$(( BASE_SEED + round * 1000 + offset ))
    BYTES_PER_TOKEN=$(python "$REPO_DIR/benchmarks/prefix_workload.py" --tokenizer "$MODEL" --revision "$MODEL_REVISION" \
      --prefixes "$prefixes" --zipf "$zipf" --prefix-len "$PREFIX_LEN" --suffix-len "$SUFFIX_LEN" \
      --requests "$requests" --seed "$RUN_SEED" --out workload.jsonl)
    DATASET=(--dataset-name custom --dataset-path "$RUN_DIR/workload.jsonl" --skip-chat-template --disable-shuffle --custom-output-len "$OUTPUT_LEN")
  fi
  INDEX_BYTES=$(awk -v t="$KV_TOKENS" -v b="$BYTES_PER_TOKEN" 'BEGIN { printf "%d", t * b }')
  echo "$w,$round,$requests,$prefixes,$zipf,$RUN_SEED,$BYTES_PER_TOKEN,$INDEX_BYTES" >>workloads.csv
}

# limit_args on|off: the gateway's flags for one arm.
limit_args() { if [[ $1 == on ]]; then echo "--max-in-flight $MAX_IN_FLIGHT"; fi; }

# requests_of WORKLOAD RATE: enough for the workload's duration.
requests_of() { local d="DURATION_$1"; echo $(( $2 * ${!d} )); }

# kill_drill NAME [bench args...]: traffic through the running gateway, and
# replica-b killed (SIGKILL, like a crash) after KILL_AFTER seconds of it.
kill_drill() {
  local name=$1 bench_pid since
  shift
  route_snapshot "$name-before"
  since=$(date +%s.%3N)
  # The client may initialize slowly. Its log, not process launch, starts the timer.
  : >"$RUN_DIR/results/$name.log"
  ( export PYTHONUNBUFFERED=1; bench "$name" "$GW" "$@" ) &
  bench_pid=$!
  if ! wait_bench_start "$name" "$bench_pid"; then
    kill "$bench_pid" 2>/dev/null || true
    wait "$bench_pid" || true
    return 1
  fi
  mark run_start "$name"
  sleep "$KILL_AFTER"
  if ! kill -0 "$bench_pid" 2>/dev/null; then
    wait "$bench_pid" || true
    echo "$name: benchmark exited before the scheduled kill" >&2
    return 1
  fi
  mark replica_kill replica-b
  stop_replica "$PG_B" "$UUID_B" KILL
  mark replica_gone replica-b
  wait "$bench_pid" || { echo "$name: vllm bench exited nonzero" >&2; return 1; }
  mark run_end "$name"
  route_snapshot "$name-after"
  assert_ledger_zero "routes/$name-after.json"
  python "$REPO_DIR/benchmarks/drill_requests.py" "gateway-$name.log" --since "$since" \
    -o "$name-requests.csv" | tee "$name-summary.json"
}

echo "workload,round,requests,prefixes,zipf,seed,bytes_per_token,index_bytes" >workloads.csv
bringup_replicas
KV_TOKENS=$(awk -F, 'NR == 2 { print $2 }' kv-capacity.csv)
[[ "$KV_TOKENS" == 192000 ]] || { echo "unexpected KV capacity: $KV_TOKENS" >&2; exit 1; }
write_manifest --experiment week5-admission --gateway-python "$GATEWAY_PYTHON" \
  --param cells="$CELLS" --param limits="$LIMITS" --param max_in_flight="$MAX_IN_FLIGHT" --param retries=1 \
  --param policy="$POLICY" --param duration_p2_s="$DURATION_P2" --param duration_p4_s="$DURATION_P4" \
  --param warmup_s="$WARMUP_SECONDS" --param seed="$BASE_SEED" --param burstiness=1.0 \
  --param ttft_slo_ms="$TTFT_SLO_MS" --param tpot_slo_ms="$TPOT_SLO_MS" \
  --param alpha="$COST_ALPHA" --param beta_p="$COST_PREFILL_MS" --param beta_d="$COST_DECODE_MS" \
  --param bytes_per_token_source=workloads.csv --param kv_cache_tokens="$KV_TOKENS" \
  --param prefix_len="$PREFIX_LEN" --param suffix_len="$SUFFIX_LEN" --param output_len="$OUTPUT_LEN" \
  --param p4_shape="random 2048/256 range_ratio=0.75" --param kill_after_s="$KILL_AFTER" \
  --param bringup_only="${BRINGUP_ONLY:-0}" --param drills_only="${DRILLS_ONLY:-0}"

# The limit on real engines: more streams at once than fit. vLLM's own gauges,
# read every 50 ms, must never show more than the limit.
reset_caches "$A" "$B"
w4_gateway bringup-limit "$POLICY" $(( KV_TOKENS * 7 )) 7.25 --max-in-flight "$MAX_IN_FLIGHT"
prefix_check bringup-limit
PYTHONPATH="$REPO_DIR" "$GATEWAY_PYTHON" -m benchmarks.limit_check --gateway "$GW" --limit "$MAX_IN_FLIGHT" \
  --model "$MODEL" --requests $(( 2 * MAX_IN_FLIGHT + 4 )) --out limit-check.json
route_snapshot bringup-limit-end
assert_ledger_zero routes/bringup-limit-end.json
stop_gateway
if [[ ${BRINGUP_ONLY:-0} == 1 ]]; then finish; exit 0; fi

if [[ ${DRILLS_ONLY:-0} == 1 ]]; then
  # 1. Week 2's kill once more: least-request, 4 requests/s, the same seed, no limit.
  reset_caches "$A" "$B"
  start_gateway drill_kill --worker replica-a="$A" --worker replica-b="$B" --policy least-request
  warm_gateway drill_kill
  SEED=$(( BASE_SEED + 7 )) kill_drill drill_kill --random-input-len 512 --random-output-len 128 --ignore-eos \
    --num-prompts 200 --request-rate 4 --save-detailed
  mark replica_start replica-b
  start_vllm "$PORT_B" vllm-b-restart.log "$DEV_B"
  PG_B=$STARTED_PID
  wait_health "$B/health" 1800
  mark replica_healthy replica-b
  sleep 5  # two health intervals: the gateway marks replica-b up again
  routing_check drill_recovery 4 replica-a replica-b
  stop_gateway

  # 2. A kill under load, with the limit: the survivor cannot take all of it.
  make_workload P2 1 "$(requests_of P2 13)"
  reset_caches "$A" "$B"
  w4_gateway drill_kill_load "$POLICY" "$INDEX_BYTES" "$BYTES_PER_TOKEN" --max-in-flight "$MAX_IN_FLIGHT"
  warm_gateway drill_kill_load
  # After the caches have filled, so that the kill is what changes the picture.
  KILL_AFTER=$(( KILL_AFTER + WARMUP_SECONDS )) SEED=$RUN_SEED kill_drill drill_kill_load "${DATASET[@]}" \
    --tokenizer "$TOKENIZER" --ignore-eos --num-prompts "$(requests_of P2 13)" --request-rate 13 \
    --burstiness 1.0 --goodput "ttft:$TTFT_SLO_MS" "tpot:$TPOT_SLO_MS" --num-warmups 0 --save-detailed
  stop_gateway
  rm -f workload.jsonl
  finish
  exit 0
fi

# run_name WORKLOAD LIMIT RATE ROUND
run_name() { echo "$1_limit-$2_rate$3_r$4"; }

echo "name,num_prompts,offered_rate,expect_output_len,max_in_flight" >expected-results.csv
MOST_ROUNDS=0
for CELL in $CELLS; do
  IFS=: read -r W RATE ROUNDS <<<"$CELL"
  if (( ROUNDS > MOST_ROUNDS )); then MOST_ROUNDS=$ROUNDS; fi
  EXPECT=$OUTPUT_LEN
  if [[ $W == P4 ]]; then EXPECT=""; fi  # mixed lengths
  for (( ROUND = 1; ROUND <= ROUNDS; ROUND++ )); do
    for LIMIT in $LIMITS; do
      DECLARED=""
      if [[ $LIMIT == on ]]; then DECLARED=$MAX_IN_FLIGHT; fi
      echo "$(run_name "$W" "$LIMIT" "$RATE" "$ROUND"),$(requests_of "$W" "$RATE"),$RATE,$EXPECT,$DECLARED" >>expected-results.csv
    done
  done
done

for (( ROUND = 1; ROUND <= MOST_ROUNDS; ROUND++ )); do
  ORDER=$(POLICIES=$LIMITS policy_order "$ROUND")  # the arm that goes first alternates
  for CELL in $CELLS; do
    IFS=: read -r W RATE ROUNDS <<<"$CELL"
    if (( ROUND > ROUNDS )); then continue; fi
    REQUESTS=$(requests_of "$W" "$RATE")
    make_workload "$W" "$ROUND" "$REQUESTS"
    for LIMIT in $ORDER; do
      NAME=$(run_name "$W" "$LIMIT" "$RATE" "$ROUND")
      reset_caches "$A" "$B"
      # shellcheck disable=SC2046  # no flag at all when the limit is off
      w4_gateway "$NAME" "$POLICY" "$INDEX_BYTES" "$BYTES_PER_TOKEN" $(limit_args "$LIMIT")
      warm_gateway "$NAME"
      SEED=$RUN_SEED routed_bench "$NAME" "${DATASET[@]}" --tokenizer "$TOKENIZER" --ignore-eos \
        --num-prompts "$REQUESTS" --request-rate "$RATE" --burstiness 1.0 \
        --goodput "ttft:$TTFT_SLO_MS" "tpot:$TPOT_SLO_MS" --num-warmups 0 --save-detailed || true
      assert_ledger_zero "routes/$NAME-before.json"
      assert_ledger_zero "routes/$NAME-after.json"
      stop_gateway
    done
    rm -f workload.jsonl
  done
done
scrape_metrics "$A/metrics" vllm-metrics-end-a.txt
scrape_metrics "$B/metrics" vllm-metrics-end-b.txt
python "$REPO_DIR/benchmarks/summarize.py" results --routes routes --expected-runs expected-results.csv \
  --events events.csv --route-samples route-samples.csv --warmup-seconds "$WARMUP_SECONDS" \
  --slo-ttft-ms "$TTFT_SLO_MS" --slo-tpot-ms "$TPOT_SLO_MS" -o summary.csv
finish
