#!/usr/bin/env bash
#SBATCH --job-name=as-w2-replicas
#SBATCH --nodes=1
#SBATCH --cpus-per-task=16
#SBATCH --mem=128G
#SBATCH --time=01:30:00
#SBATCH --output=slurm-%j.out
#
# Week 2 principal comparison: one vs. two TP=1 vLLM replicas behind the
# gateway (docs/reports/02-distributed.md). Needs two GPUs on one node. Run the
# bring-up alone first; it stops before the matrix (about 5 minutes):
#   BRINGUP_ONLY=1 GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week2-replicas.sbatch w2-bringup
#   GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week2-replicas.sbatch
#
# Conditions, all through the gateway, with both replicas loaded throughout:
#   A  one worker (replica-a), round robin; replica-b stays idle
#   B  two workers, round robin
#   C  two workers, least-request; concurrency 32, paired with B in every round
# Each condition gets a fresh gateway and an uncounted warm-up, then a closed-
# loop sweep: 512 input / 128 output tokens with --ignore-eos, 20 x concurrency
# prompts. Rounds rotate condition order, and runs at
# the same round and concurrency share a seed, so A and B see the same prompts.
# Prefix caching is off; the other engine flags are Week 1's VLLM_ARGS.
#
# Every measured run sits between two /debug/workers snapshots. Check them with
#   python benchmarks/summarize.py <run>/results --expect-output-len 128 \
#     --routes <run>/routes --expected-runs <run>/expected-results.csv
# route-samples.csv (1 Hz), events.csv (timeline), gpu.csv and gateway-cpu-*.csv
# explain the numbers.

source "$REPO_DIR/deploy/slurm/common.sh"
setup_env

CONCURRENCY=${CONCURRENCY:-"1 8 16 32 64"}
ROUNDS=${ROUNDS:-3}
BASE_SEED=${SEED:-1}
# Check the flag name with `vllm serve --help` for the pinned vLLM version.
VLLM_ARGS="$VLLM_ARGS --no-enable-prefix-caching"

bringup_replicas
write_manifest --experiment week2-replicas --gateway-python "$GATEWAY_PYTHON" \
  --param conditions="A B C" --param concurrency="$CONCURRENCY" --param rounds="$ROUNDS" \
  --param seed="$BASE_SEED" --param input_len=512 --param output_len=128 \
  --param bringup_only="${BRINGUP_ONLY:-0}"
if [[ ${BRINGUP_ONLY:-0} == 1 ]]; then
  finish
  exit 0
fi

# condition_gateway CONDITION SEGMENT
condition_gateway() {
  case $1 in
    A) start_gateway "$2" --worker replica-a="$A" --policy round-robin ;;
    B) start_gateway "$2" --worker replica-a="$A" --worker replica-b="$B" --policy round-robin ;;
    C) start_gateway "$2" --worker replica-a="$A" --worker replica-b="$B" --policy least-request ;;
  esac
}

condition_order() {
  case $(( $1 % 3 )) in
    1) echo "A B C" ;;
    2) echo "C B A" ;;
    0) echo "A C B" ;;
  esac
}

condition_levels() {
  if [[ $1 == C ]]; then echo 32; else echo "$CONCURRENCY"; fi
}

printf 'name,num_prompts\n' >expected-results.csv
for (( ROUND = 1; ROUND <= ROUNDS; ROUND++ )); do
  for COND in $(condition_order "$ROUND"); do
    for C in $(condition_levels "$COND"); do
      printf '%s_c%s_r%s,%s\n' "$COND" "$C" "$ROUND" "$(( C * 20 ))" >>expected-results.csv
    done
  done
done

for (( ROUND = 1; ROUND <= ROUNDS; ROUND++ )); do
  for COND in $(condition_order "$ROUND"); do
    condition_gateway "$COND" "${COND}_r${ROUND}"
    warm_gateway "${COND}_r${ROUND}"
    for C in $(condition_levels "$COND"); do
      SEED=$(( BASE_SEED + ROUND * 1000 + C )) routed_bench "${COND}_c${C}_r${ROUND}" \
        --random-input-len 512 --random-output-len 128 --ignore-eos \
        --num-prompts $(( C * 20 )) --max-concurrency "$C" --request-rate inf || continue
    done
    stop_gateway
  done
done

scrape_metrics "$A/metrics" vllm-metrics-end-a.txt
scrape_metrics "$B/metrics" vllm-metrics-end-b.txt
finish
