#!/usr/bin/env bash
#SBATCH --job-name=as-gw-overhead
#SBATCH --nodes=1
#SBATCH --cpus-per-task=8
#SBATCH --mem=64G
#SBATCH --time=01:00:00
#SBATCH --output=slurm-%j.out
#
# Same workload sent straight to vLLM and through the gateway, in one
# allocation, to measure the proxy's overhead on TTFT and inter-token latency.
#
# Build the gateway on your Mac first and sync it with the repo:
#   make build-linux   # -> bin/linux-amd64/gateway (bin/ is gitignored, so copy it explicitly)

source "$REPO_DIR/deploy/slurm/common.sh"
setup_env

GATEWAY_BIN="$REPO_DIR/bin/linux-amd64/gateway"
[[ -x "$GATEWAY_BIN" ]] || { echo "missing $GATEWAY_BIN; run make build-linux and copy it" >&2; exit 1; }

VLLM=http://127.0.0.1:8000
GW=http://127.0.0.1:8080
RATE=${RATE:-4}
PROMPTS=${PROMPTS:-200}
SEED=${SEED:-1}

start_gpu_sampler gpu.csv
start_vllm 8000 vllm-server.log
wait_health "$VLLM/health" 1800

"$GATEWAY_BIN" -listen 127.0.0.1:8080 -upstream "$VLLM" 2>gateway.log &
BG_PIDS+=($!)
wait_health "$GW/healthz" 30

write_manifest --experiment gateway-overhead --param rate="$RATE" --param prompts="$PROMPTS" --param seed="$SEED"

bench warmup "$VLLM" --random-input-len 256 --random-output-len 32 --num-prompts 10 --max-concurrency 1

# Alternate direct and gateway runs, and change the seed each round so
# repeated prompts do not hit the prefix cache.
for ROUND in 1 2 3; do
  S=$(( SEED + ROUND ))
  SEED=$S bench "direct_r${ROUND}" "$VLLM" --random-input-len 512 --random-output-len 128 \
    --ignore-eos --num-prompts "$PROMPTS" --request-rate "$RATE"
  SEED=$S bench "gateway_r${ROUND}" "$GW" --random-input-len 512 --random-output-len 128 \
    --ignore-eos --num-prompts "$PROMPTS" --request-rate "$RATE"
done

scrape_metrics "$VLLM/metrics" vllm-metrics-end.txt
echo "done: $RUN_DIR"
