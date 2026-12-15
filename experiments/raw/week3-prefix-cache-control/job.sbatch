#!/usr/bin/env bash
#SBATCH --job-name=as-w3-cache-ab
#SBATCH --nodes=1
#SBATCH --cpus-per-task=8
#SBATCH --mem=64G
#SBATCH --time=00:30:00
source "$REPO_DIR/deploy/slurm/common.sh"
setup_env
export TZ=UTC
GATEWAY_PYTHON=${GATEWAY_PYTHON:-python}
job_ports
A="http://127.0.0.1:$PORT_A" GW="http://127.0.0.1:$GW_PORT"
device=${CUDA_VISIBLE_DEVICES:?requires one allocated GPU}
[[ $device != *,* ]]
write_manifest --experiment week3-prefix-cache-control --gateway-python "$GATEWAY_PYTHON" --param seed=1017 --param concurrency=16 --param requests=320 --param input_len=512 --param shared_prefix_len=256 --param output_len=128 --param order=off,on --param gpu_timezone=UTC
start_gpu_sampler gpu.csv
start_route_sampler route-samples.csv
printf "name,num_prompts
cache_off,320
cache_on,320
" >expected-results.csv
for side in off on; do
  flag=--no-enable-prefix-caching
  if [[ $side == on ]]; then flag=--enable-prefix-caching; fi
  mark replica_start "cache_$side"
  start_vllm "$PORT_A" "vllm-$side.log" "$device" "$flag"
  replica_pid=$STARTED_PID
  wait_health "$A/health" 360
  mark replica_healthy "cache_$side"
  check_replica "$A"
  prove_placement "placement-$side.csv" replica-a="$replica_pid"
  uuid=$(awk -F, '$1 == "replica-a" {print $2; exit}' "placement-$side.csv")
  if [[ $side == off ]]; then first_uuid=$uuid; else [[ $uuid == "$first_uuid" ]]; fi
  start_gateway "cache_$side" --worker replica-a="$A" --policy round-robin
  warm_gateway "cache_$side"
  curl -fsS "$A/metrics" >"vllm-metrics-$side-before.txt"
  SEED=1017 routed_bench "cache_$side" --random-input-len 256 --random-prefix-len 256 \
    --random-output-len 128 --ignore-eos --num-prompts 320 --max-concurrency 16 --request-rate inf
  curl -fsS "$A/metrics" >"vllm-metrics-$side-after.txt"
  stop_gateway
  mark replica_stop "cache_$side"
  stop_replica "$replica_pid" "$uuid"
done
python "$REPO_DIR/benchmarks/summarize.py" results --expect-output-len 128 --routes routes --expected-runs expected-results.csv -o summary.csv
finish
