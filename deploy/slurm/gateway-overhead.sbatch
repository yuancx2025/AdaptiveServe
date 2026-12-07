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
# The gateway is one Python process on one event loop, so its CPU use is
# sampled too (gateway-cpu.csv): near 100% means the gateway, not vLLM, is
# the bottleneck.
#
# The gateway runs with $GATEWAY_PYTHON from site.env (needs uvicorn + httpx).
# To compare against the tagged Go gateway (go-gateway-v0.1), build it and pass
#   GATEWAY_CMD=/path/to/gateway deploy/slurm/submit.sh deploy/slurm/gateway-overhead.sbatch gw-overhead-go

source "$REPO_DIR/deploy/slurm/common.sh"
setup_env

GATEWAY_PYTHON=${GATEWAY_PYTHON:-python}
GATEWAY_CMD=${GATEWAY_CMD:-"$GATEWAY_PYTHON -m gateway"}
if [[ "$GATEWAY_CMD" == *" -m gateway" ]]; then
  "$GATEWAY_PYTHON" -c 'import httpx, uvicorn' \
    || { echo "$GATEWAY_PYTHON lacks uvicorn/httpx; see GATEWAY_PYTHON in site.env.example" >&2; exit 1; }
fi

VLLM=http://127.0.0.1:8000
GW=http://127.0.0.1:8080
RATE=${RATE:-4}
PROMPTS=${PROMPTS:-200}
SEED=${SEED:-1}

start_gpu_sampler gpu.csv
start_vllm 8000 vllm-server.log
wait_health "$VLLM/health" 1800

# PYTHONPATH makes `-m gateway` importable from the run directory. Go's flag
# package also accepts --listen/--upstream, so GATEWAY_CMD can be either.
# shellcheck disable=SC2086  # GATEWAY_CMD is a command line on purpose
PYTHONPATH="$REPO_DIR" $GATEWAY_CMD --listen 127.0.0.1:8080 --upstream "$VLLM" 2>gateway.log &
GW_PID=$!
BG_PIDS+=($GW_PID)
wait_health "$GW/healthz" 30
start_proc_sampler "$GW_PID" gateway-cpu.csv

write_manifest --experiment gateway-overhead --param rate="$RATE" --param prompts="$PROMPTS" --param seed="$SEED" \
  --param gateway_cmd="$GATEWAY_CMD"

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
