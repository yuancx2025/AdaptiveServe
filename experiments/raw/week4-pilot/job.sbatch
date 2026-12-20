#!/usr/bin/env bash
#SBATCH --job-name=as-w4-cost
#SBATCH --nodes=1
#SBATCH --cpus-per-task=16
#SBATCH --mem=128G
#SBATCH --time=02:00:00
#SBATCH --output=slurm-%j.out
# Two-GPU, paired open-loop cost routing benchmark. See Week 4 plan.
source "$REPO_DIR/deploy/slurm/common.sh"
setup_env

POLICIES=${POLICIES:-"round-robin least-request prefix-aware cost-aware"}
WORKLOADS=${WORKLOADS:-"P2 P3"}
ROUNDS=${ROUNDS:-3}
REQUESTS=${REQUESTS:-1600}
LOAD_GAP=${LOAD_GAP:-8}
BASE_SEED=${SEED:-1}
PREFIX_LEN=3072 SUFFIX_LEN=192 OUTPUT_LEN=64
: "${COST_ALPHA:?set COST_ALPHA explicitly (pilot or registered prediction)}"
: "${TTFT_SLO_MS:?set TTFT SLO in milliseconds}"
: "${TPOT_SLO_MS:?set TPOT SLO in milliseconds}"
COST_PREFILL_MS=${COST_PREFILL_MS:-0.07256}
COST_DECODE_MS=${COST_DECODE_MS:-1.27}
VLLM_ARGS="$VLLM_ARGS --enable-prefix-caching"
export VLLM_SERVER_DEV_MODE=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
TOKENIZER="$HF_HOME/hub/models--${MODEL//\//--}/snapshots/$MODEL_REVISION"
rates_for() {
  local key="RATES_$1"
  local rates=${!key:-${RATES:-}}
  [[ -n "$rates" ]] || { echo "No rates for $1" >&2; return 1; }
  echo "$rates"
}
w4_gateway() {
  prefix_gateway "$1" "$2" "$3" --cost-bytes-per-token "$4" \
    --cost-queue-weight "$COST_ALPHA" --cost-prefill-ms-per-token "$COST_PREFILL_MS" \
    --cost-decode-ms-per-token "$COST_DECODE_MS" --cost-default-output-tokens 256
}
assert_ledger_zero() {
  python - "$1" <<'PY'
import json, sys
for worker in json.load(open(sys.argv[1]))["workers"]:
    assert worker["in_flight"] == worker["reserved_prefill_tokens"] == worker["reserved_decode_tokens"] == 0, worker["id"]
PY
}
# Validate workload/rate settings before starting engines.
for W in $WORKLOADS; do
  [[ "$W" == P4 ]] || workload_shape "$W" >/dev/null
  RATE_LIST=$(rates_for "$W")
  for R in $RATE_LIST; do
    [[ "$R" =~ ^[0-9]+([.][0-9]+)?$ ]] && awk -v r="$R" 'BEGIN {exit !(r > 0)}' || exit 1
  done
done
[[ -r "$TOKENIZER/tokenizer.json" ]]
bringup_replicas
KV_TOKENS=$(awk -F, 'NR == 2 { print $2 }' kv-capacity.csv)
[[ "$KV_TOKENS" == 192000 ]] || { echo "unexpected KV capacity: $KV_TOKENS" >&2; exit 1; }
reset_caches "$A" "$B"
w4_gateway bringup-cost-aware cost-aware $(( KV_TOKENS * 7 )) 7.25
prefix_check bringup-cost-aware
assert_ledger_zero routes/bringup-cost-aware-after.json
stop_gateway
write_manifest --experiment week4-cost --gateway-python "$GATEWAY_PYTHON" \
  --param policies="$POLICIES" --param workloads="$WORKLOADS" --param rounds="$ROUNDS" \
  --param requests="$REQUESTS" --param seed="$BASE_SEED" --param rate_default="${RATES:-}" \
  --param rates_P1="${RATES_P1:-}" --param rates_P2="${RATES_P2:-}" \
  --param rates_P3="${RATES_P3:-}" --param rates_P4="${RATES_P4:-}" \
  --param burstiness=1.0 --param ttft_slo_ms="$TTFT_SLO_MS" --param tpot_slo_ms="$TPOT_SLO_MS" \
  --param alpha="$COST_ALPHA" --param beta_p="$COST_PREFILL_MS" --param beta_d="$COST_DECODE_MS" \
  --param bytes_per_token_source=workloads.csv --param kv_cache_tokens="$KV_TOKENS" \
  --param prefix_len="$PREFIX_LEN" --param suffix_len="$SUFFIX_LEN" --param output_len="$OUTPUT_LEN" \
  --param p4_shape="random 2048/256 range_ratio=0.75" --param load_gap="$LOAD_GAP" \
  --param bringup_only="${BRINGUP_ONLY:-0}"
if [[ ${BRINGUP_ONLY:-0} == 1 ]]; then finish; exit 0; fi

printf 'name,num_prompts,offered_rate,expect_output_len\n' >expected-results.csv
for (( ROUND = 1; ROUND <= ROUNDS; ROUND++ )); do
  for W in $WORKLOADS; do
    EXPECT=$OUTPUT_LEN
    [[ "$W" != P4 ]] || EXPECT=""
    for R in $(rates_for "$W"); do
      for POLICY in $POLICIES; do
        printf '%s_%s_rate%s_r%s,%s,%s,%s\n' "$W" "$POLICY" "$R" "$ROUND" "$REQUESTS" "$R" "$EXPECT" >>expected-results.csv
      done
    done
  done
done

echo "workload,round,prefixes,zipf,seed,bytes_per_token,index_bytes" >workloads.csv
for (( ROUND = 1; ROUND <= ROUNDS; ROUND++ )); do
  for W in $WORKLOADS; do
    if [[ "$W" == P4 ]]; then
      PREFIXES=0 ZIPF=0 OFFSET=400
      RUN_SEED=$(( BASE_SEED + ROUND * 1000 + OFFSET ))
      python "$REPO_DIR/benchmarks/random_workload_stats.py" --tokenizer "$TOKENIZER" --requests "$REQUESTS" \
        --seed "$RUN_SEED" --out "workload-P4-r$ROUND.json" >"workload-P4-r$ROUND.log"
      BYTES_PER_TOKEN=$(python -c 'import json,sys; print(round(json.load(open(sys.argv[1]))["bytes_per_token"], 3))' "workload-P4-r$ROUND.json")
      DATASET=(--dataset-name random --random-input-len 2048 --random-output-len 256 --random-range-ratio 0.75 --random-prefix-len 0)
    else
      read -r PREFIXES ZIPF OFFSET <<<"$(workload_shape "$W")"
      RUN_SEED=$(( BASE_SEED + ROUND * 1000 + OFFSET ))
      BYTES_PER_TOKEN=$(python "$REPO_DIR/benchmarks/prefix_workload.py" --tokenizer "$MODEL" --revision "$MODEL_REVISION" \
        --prefixes "$PREFIXES" --zipf "$ZIPF" --prefix-len "$PREFIX_LEN" --suffix-len "$SUFFIX_LEN" \
        --requests "$REQUESTS" --seed "$RUN_SEED" --out workload.jsonl)
      DATASET=(--dataset-name custom --dataset-path "$RUN_DIR/workload.jsonl" --skip-chat-template --disable-shuffle --custom-output-len "$OUTPUT_LEN")
    fi
    INDEX_BYTES=$(awk -v t="$KV_TOKENS" -v b="$BYTES_PER_TOKEN" 'BEGIN { printf "%d", t * b }')
    echo "$W,$ROUND,$PREFIXES,$ZIPF,$RUN_SEED,$BYTES_PER_TOKEN,$INDEX_BYTES" >>workloads.csv
    for R in $(rates_for "$W"); do
      for POLICY in $(policy_order "$ROUND"); do
        NAME=${W}_${POLICY}_rate${R}_r${ROUND}
        reset_caches "$A" "$B"
        w4_gateway "$NAME" "$POLICY" "$INDEX_BYTES" "$BYTES_PER_TOKEN"
        warm_gateway "$NAME"
        SEED=$RUN_SEED routed_bench "$NAME" "${DATASET[@]}" --tokenizer "$TOKENIZER" --ignore-eos \
          --num-prompts "$REQUESTS" --request-rate "$R" --burstiness 1.0 \
          --goodput "ttft:$TTFT_SLO_MS" "tpot:$TPOT_SLO_MS" --num-warmups 0 --save-detailed || true
        assert_ledger_zero "routes/$NAME-before.json"
        assert_ledger_zero "routes/$NAME-after.json"
        stop_gateway
      done
    done
    rm -f workload.jsonl
  done
done
scrape_metrics "$A/metrics" vllm-metrics-end-a.txt
scrape_metrics "$B/metrics" vllm-metrics-end-b.txt
python "$REPO_DIR/benchmarks/summarize.py" results --routes routes --expected-runs expected-results.csv \
  --events events.csv --route-samples route-samples.csv -o summary.csv
finish
