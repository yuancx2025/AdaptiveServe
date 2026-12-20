#!/usr/bin/env bash
#SBATCH --job-name=as-w3-prefix
#SBATCH --nodes=1
#SBATCH --cpus-per-task=16
#SBATCH --mem=128G
#SBATCH --time=02:00:00
#SBATCH --output=slurm-%j.out
#
# Week 3: does following the prefix cache pay? (docs/reports/03-prefix-routing.md)
# Needs two GPUs on one node. Run the bring-up alone first:
#   BRINGUP_ONLY=1 GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week3-prefix.sbatch w3-bringup
#   GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week3-prefix.sbatch
#
# Every request has a 3,072-token shared prefix, a 192-token suffix of its own
# and 64 output tokens. A replica's cache holds about 62 such prefixes.
#   P1  20 prefixes, equally popular: fit in either replica (control)
#   P2  80 prefixes, equally popular: fit in two replicas, not in one
#   P3  80 prefixes, Zipf 1.1: a few hot ones can overload their replica
#
# Runs are named WORKLOAD_POLICY_rROUND. Within a round, every policy gets the
# same prompt file. The policy that goes first rotates from round to round.
# Each run starts with empty caches and a fresh gateway, and the gateway keeps
# its prefix index under every policy, so predicted and counted cache hits can
# be compared in every run. Check the runs with
#   python benchmarks/summarize.py <run>/results --expect-output-len 64 \
#     --routes <run>/routes --expected-runs <run>/expected-results.csv
#
# Week 4 adds a policy: POLICIES="round-robin least-request ..." selects any
# that the gateway knows.

source "$REPO_DIR/deploy/slurm/common.sh"
setup_env

POLICIES=${POLICIES:-"least-request prefix-aware prefix-hash"}
WORKLOADS=${WORKLOADS:-"P1 P2 P3"}
ROUNDS=${ROUNDS:-3}
REQUESTS=${REQUESTS:-1600}
CLIENTS=${CLIENTS:-32}
LOAD_GAP=${LOAD_GAP:-8}
BASE_SEED=${SEED:-1}
PREFIX_LEN=3072 SUFFIX_LEN=192 OUTPUT_LEN=64
VLLM_ARGS="$VLLM_ARGS --enable-prefix-caching"
export VLLM_SERVER_DEV_MODE=1  # for /reset_prefix_cache; replicas listen on loopback only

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
  start_gateway "$1" --worker replica-a="$A" --worker replica-b="$B" --policy "$2" \
    --prefix-index-bytes "$3" --affinity-load-gap "$LOAD_GAP"
}

# Before any GPU work: the workloads exist, and this tokenizer can write them.
for W in $WORKLOADS; do workload_shape "$W" >/dev/null; done
python "$REPO_DIR/benchmarks/prefix_workload.py" --tokenizer "$MODEL" --revision "$MODEL_REVISION" --prefixes 2 \
  --prefix-len "$PREFIX_LEN" --suffix-len "$SUFFIX_LEN" --requests 4 --seed 0 --out workload.jsonl >/dev/null
rm -f workload.jsonl

bringup_replicas
KV_TOKENS=$(awk -F, 'NR == 2 { print $2 }' kv-capacity.csv)
reset_caches "$A" "$B"
prefix_gateway bringup-prefix-aware prefix-aware $(( KV_TOKENS * 4 ))
prefix_check
stop_gateway
write_manifest --experiment week3-prefix --gateway-python "$GATEWAY_PYTHON" \
  --param policies="$POLICIES" --param workloads="$WORKLOADS" --param rounds="$ROUNDS" \
  --param requests="$REQUESTS" --param concurrency="$CLIENTS" --param seed="$BASE_SEED" \
  --param prefix_len="$PREFIX_LEN" --param suffix_len="$SUFFIX_LEN" --param output_len="$OUTPUT_LEN" \
  --param load_gap="$LOAD_GAP" --param kv_cache_tokens="$KV_TOKENS" --param bringup_only="${BRINGUP_ONLY:-0}"
if [[ ${BRINGUP_ONLY:-0} == 1 ]]; then
  finish
  exit 0
fi

printf 'name,num_prompts\n' >expected-results.csv
for (( ROUND = 1; ROUND <= ROUNDS; ROUND++ )); do
  for W in $WORKLOADS; do
    for POLICY in $POLICIES; do
      printf '%s_%s_r%s,%s\n' "$W" "$POLICY" "$ROUND" "$REQUESTS" >>expected-results.csv
    done
  done
done

echo "workload,round,prefixes,zipf,seed,bytes_per_token,index_bytes" >workloads.csv
for (( ROUND = 1; ROUND <= ROUNDS; ROUND++ )); do
  for W in $WORKLOADS; do
    read -r PREFIXES ZIPF OFFSET <<<"$(workload_shape "$W")"
    RUN_SEED=$(( BASE_SEED + ROUND * 1000 + OFFSET ))
    # The file holds generated words only. It is deleted after its runs;
    # workloads.csv has what is needed to write it again.
    BYTES_PER_TOKEN=$(python "$REPO_DIR/benchmarks/prefix_workload.py" --tokenizer "$MODEL" --revision "$MODEL_REVISION" \
      --prefixes "$PREFIXES" --zipf "$ZIPF" --prefix-len "$PREFIX_LEN" --suffix-len "$SUFFIX_LEN" \
      --requests "$REQUESTS" --seed "$RUN_SEED" --out workload.jsonl)
    INDEX_BYTES=$(awk -v t="$KV_TOKENS" -v b="$BYTES_PER_TOKEN" 'BEGIN { printf "%d", t * b }')
    echo "$W,$ROUND,$PREFIXES,$ZIPF,$RUN_SEED,$BYTES_PER_TOKEN,$INDEX_BYTES" >>workloads.csv
    for POLICY in $(policy_order "$ROUND"); do
      NAME=${W}_${POLICY}_r${ROUND}
      reset_caches "$A" "$B"
      prefix_gateway "$NAME" "$POLICY" "$INDEX_BYTES"
      warm_gateway "$NAME"
      # --skip-chat-template: vLLM would otherwise wrap each prompt in the
      # chat template, and the prompts would no longer be the planned length.
      SEED=$RUN_SEED routed_bench "$NAME" --dataset-name custom --dataset-path "$RUN_DIR/workload.jsonl" \
        --skip-chat-template --disable-shuffle --custom-output-len "$OUTPUT_LEN" --ignore-eos \
        --num-prompts "$REQUESTS" --max-concurrency "$CLIENTS" --request-rate inf || true
      stop_gateway
    done
    rm -f workload.jsonl
  done
done

scrape_metrics "$A/metrics" vllm-metrics-end-a.txt
scrape_metrics "$B/metrics" vllm-metrics-end-b.txt
finish
