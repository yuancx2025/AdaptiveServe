#!/usr/bin/env bash
#SBATCH --job-name=as-w4-p5-pilot
#SBATCH --nodes=1
#SBATCH --cpus-per-task=16
#SBATCH --mem=128G
#SBATCH --time=01:00:00
#SBATCH --output=slurm-%j.out
# Bounded P5 feasibility pilot only; never launches confirmation.
source "$REPO_DIR/deploy/slurm/common.sh"
setup_env
export PYTHONPATH="$REPO_DIR" VLLM_SERVER_DEV_MODE=1 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
VLLM_ARGS="$VLLM_ARGS --enable-prefix-caching"
TOKENIZER="$HF_HOME/hub/models--${MODEL//\//--}/snapshots/$MODEL_REVISION"
[[ -r "$TOKENIZER/tokenizer.json" ]]
python -m benchmarks.week4_replay prepare --tokenizer "$TOKENIZER" --candidate C1 --rate 6 --seed 5101 \
  --measured 400 --output trace-private.jsonl --metadata trace-meta.json
BYTES_PER_TOKEN=$(python -c 'import json; print(json.load(open("trace-meta.json"))["bytes_per_token"])')
bringup_replicas
KV_TOKENS=$(awk -F, 'NR == 2 { print $2 }' kv-capacity.csv)
[[ "$KV_TOKENS" == 192000 ]]
INDEX_BYTES=$(awk -v t="$KV_TOKENS" -v b="$BYTES_PER_TOKEN" 'BEGIN { printf "%d", t * b }')
write_manifest --experiment week4-p5-pilot --gateway-python "$GATEWAY_PYTHON" \
  --param candidate=C1 --param rate=6 --param seed=5101 --param measured=400 --param prelude_s=60 \
  --param policies="least-request affinity-only prefix-aware cost-aware" --param alpha=0.1 \
  --param beta_p=0.07256 --param beta_d=1.27 --param bytes_per_token="$BYTES_PER_TOKEN" \
  --param kv_cache_tokens="$KV_TOKENS" --param ttft_slo_ms=1000 --param tpot_slo_ms=40
mkdir -p client joined
for LABEL in least-request affinity-only prefix-aware cost-aware; do
  NAME="P5-$LABEL"
  POLICY="$LABEL" GAP=8
  if [[ "$LABEL" == affinity-only ]]; then POLICY=prefix-aware; GAP=1000000; fi
  reset_caches "$A" "$B"
  LOAD_GAP="$GAP" prefix_gateway "$NAME" "$POLICY" "$INDEX_BYTES" \
    --cost-bytes-per-token "$BYTES_PER_TOKEN" --cost-queue-weight 0.1 \
    --cost-prefill-ms-per-token 0.07256 --cost-decode-ms-per-token 1.27 \
    --benchmark-route-diagnostics
  # No inference warm-up outside the replay; prelude is part of identical trace.
  route_snapshot "$NAME-before"
  mark run_start "$NAME"
  "$GATEWAY_PYTHON" -m benchmarks.week4_replay replay --gateway "$GW" --model "$MODEL" \
    --cell "$NAME" --trace trace-private.jsonl --output "client/$NAME.csv"
  mark run_end "$NAME"
  route_snapshot "$NAME-after"
  stop_gateway
  "$GATEWAY_PYTHON" -m benchmarks.week4_replay join --client "client/$NAME.csv" \
    --log "gateway-$NAME.log" --output "joined/$NAME.csv"
done
"$GATEWAY_PYTHON" -m benchmarks.week4_pilot "$RUN_DIR"
finish
