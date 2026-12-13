#!/usr/bin/env bash
#SBATCH --job-name=as-w1-baseline
#SBATCH --nodes=1
#SBATCH --cpus-per-task=8
#SBATCH --mem=64G
#SBATCH --time=01:30:00
#SBATCH --output=slurm-%j.out
#
# Week 1 single-GPU baseline for stock vLLM:
#   1. TTFT vs prompt length, one request at a time
#   2. a small concurrency sweep at a fixed prompt/output length
# Submit with: deploy/slurm/submit.sh deploy/slurm/week1-baseline.sbatch
# Check flags against `vllm bench serve --help` for your pinned vLLM version.
#
# Prefix caching stays on (stock vLLM). Each run gets its own seed instead, so
# no run replays another run's prompts: with one seed, the random dataset
# repeats the same prompts and later runs would be served from the cache.
# vllm-metrics-prefix-cache.txt records the cache counters as evidence.

source "$REPO_DIR/deploy/slurm/common.sh"
setup_env

INPUT_LENS=${INPUT_LENS:-"128 512 1024 2048 3072"}
CONCURRENCY=${CONCURRENCY:-"1 2 4 8 16"}
OUTPUT_LEN=${OUTPUT_LEN:-128}
BASE_SEED=${SEED:-1}
RUNS=0  # bench runs so far; run N uses seed BASE_SEED + N
BASE=http://127.0.0.1:8000

start_gpu_sampler gpu.csv
start_vllm 8000 vllm-server.log
wait_health "$BASE/health" 1800
scrape_metrics "$BASE/metrics" vllm-metrics-start.txt
write_manifest --experiment week1-baseline \
  --param input_lens="$INPUT_LENS" --param concurrency="$CONCURRENCY" \
  --param output_len="$OUTPUT_LEN" --param seed="$BASE_SEED"

# Warm up (CUDA init, allocator, first-request costs) and discard. A failed
# warm-up stops the job.
SEED=$BASE_SEED bench warmup "$BASE" --random-input-len 256 --random-output-len 32 --num-prompts 10 --max-concurrency 1

# 1. TTFT vs prompt length. --ignore-eos fixes the output length so runs compare.
for IN in $INPUT_LENS; do
  RUNS=$(( RUNS + 1 ))
  SEED=$(( BASE_SEED + RUNS )) bench "ttft_in${IN}" "$BASE" --random-input-len "$IN" --random-output-len "$OUTPUT_LEN" \
    --ignore-eos --num-prompts 20 --max-concurrency 1 --request-rate inf || continue
done

# 2. Concurrency sweep: closed loop with C requests in flight.
for C in $CONCURRENCY; do
  RUNS=$(( RUNS + 1 ))
  SEED=$(( BASE_SEED + RUNS )) bench "conc_c${C}" "$BASE" --random-input-len 512 --random-output-len "$OUTPUT_LEN" \
    --ignore-eos --num-prompts $(( C * 20 )) --max-concurrency "$C" --request-rate inf || continue
done

scrape_metrics "$BASE/metrics" vllm-metrics-end.txt
prefix_cache_evidence
finish
