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
# Prefix caching is off for this job: each direct/gateway pair replays the same
# prompts, so with the cache on, the second run of a pair would skip prefill
# and look faster than it is.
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
GATEWAY_VERSIONS_FROM=""  # the Python whose package versions the manifest records
if [[ "$GATEWAY_CMD" == *" -m gateway" ]]; then
  "$GATEWAY_PYTHON" -c 'import httpx, uvicorn' \
    || { echo "$GATEWAY_PYTHON lacks uvicorn/httpx; see GATEWAY_PYTHON in site.env.example" >&2; exit 1; }
  GATEWAY_VERSIONS_FROM=$GATEWAY_PYTHON
fi

job_ports
VLLM=http://127.0.0.1:$PORT_A
GW=http://127.0.0.1:$GW_PORT
RATE=${RATE:-4}
PROMPTS=${PROMPTS:-200}
SEED=${SEED:-1}

# Check the flag name with `vllm serve --help` for the pinned vLLM version.
VLLM_ARGS="$VLLM_ARGS --no-enable-prefix-caching"

start_gpu_sampler gpu.csv
start_vllm "$PORT_A" vllm-server.log
wait_health "$VLLM/health" 1800
scrape_metrics "$VLLM/metrics" vllm-metrics-start.txt

# PYTHONPATH makes `-m gateway` importable from the run directory. Go's flag
# package also accepts --listen/--upstream, so GATEWAY_CMD can be either.
# shellcheck disable=SC2086  # GATEWAY_CMD is a command line on purpose
PYTHONPATH="$REPO_DIR" $GATEWAY_CMD --listen "127.0.0.1:$GW_PORT" --upstream "$VLLM" 2>gateway.log &
GW_PID=$!
BG_PIDS+=($GW_PID)
wait_health "$GW/healthz" 30
start_proc_sampler "$GW_PID" gateway-cpu.csv

write_manifest --experiment gateway-overhead --param rate="$RATE" --param num_prompts="$PROMPTS" --param seed="$SEED" \
  --param gateway_cmd="$GATEWAY_CMD" --gateway-python "$GATEWAY_VERSIONS_FROM"

printf 'name,num_prompts\n' >expected-results.csv
for ROUND in 1 2 3; do
  printf 'direct_r%s,%s\ngateway_r%s,%s\n' "$ROUND" "$PROMPTS" "$ROUND" "$PROMPTS" >>expected-results.csv
done

bench warmup "$VLLM" --random-input-len 256 --random-output-len 32 --num-prompts 10 --max-concurrency 1

# Each round sends the same prompts (one seed) direct and through the gateway:
# a paired comparison. The order alternates, so drift during the job (clocks,
# temperature, allocator state) does not always favor the same side.
for ROUND in 1 2 3; do
  PAIR_SEED=$(( SEED + ROUND ))
  if (( ROUND % 2 )); then ORDER="direct gateway"; else ORDER="gateway direct"; fi
  for SIDE in $ORDER; do
    if [[ $SIDE == gateway ]]; then URL=$GW; else URL=$VLLM; fi
    SEED=$PAIR_SEED bench "${SIDE}_r${ROUND}" "$URL" --random-input-len 512 --random-output-len 128 \
      --ignore-eos --num-prompts "$PROMPTS" --request-rate "$RATE" || continue
  done
done

scrape_metrics "$VLLM/metrics" vllm-metrics-end.txt
prefix_cache_evidence
finish
