#!/usr/bin/env bash
# Start real vLLM on a CPU with a tiny random-weight model, for work on the
# cache index without a GPU. The text it generates is noise and its speed means
# nothing, but its cache, its events and its cached_tokens are vLLM's own.
#
#   VLLM_BIN=.../bin/vllm CPU_MODEL=.../qwen3 scripts/cpu-vllm.sh DIR NAME PORT [BLOCKS] [MAX_LEN]
#
# CPU_MODEL is a directory with the model's config.json and tokenizer files; no
# weights are needed. DIR gets the log and the two event sockets, NAME.pub and
# NAME.rep. Socket paths can have about 100 bytes, so use a short DIR such as one
# from `mktemp -d /tmp/kv.XXXX`, which is also private to you: events contain
# prompts. Prints the PID and returns at once; wait for /health.
set -euo pipefail

DIR=${1:?usage: cpu-vllm.sh DIR NAME PORT [BLOCKS] [MAX_LEN]}
NAME=${2:?missing NAME}
PORT=${3:?missing PORT}
BLOCKS=${4:-3000}
MAX_LEN=${5:-4096}
: "${VLLM_BIN:?set VLLM_BIN to the vllm command of a CPU install}"
: "${CPU_MODEL:?set CPU_MODEL to a directory with config.json and tokenizer.json}"

# One layer, one 128-wide head, 64-token blocks in float16: 2 x 128 x 2 x 64 bytes.
BLOCK_BYTES=32768
TINY='{"num_hidden_layers": 1, "hidden_size": 128, "intermediate_size": 256, "num_attention_heads": 1, "num_key_value_heads": 1, "head_dim": 128}'
EVENTS=$(printf '{"enable_kv_cache_events": true, "publisher": "zmq", "endpoint": "ipc://%s/%s.pub", "replay_endpoint": "ipc://%s/%s.rep", "buffer_steps": %d}' \
  "$DIR" "$NAME" "$DIR" "$NAME" "${KV_BUFFER_STEPS:-100000}")

# VLLM_SERVER_DEV_MODE enables /reset_prefix_cache; the server listens on loopback only.
VLLM_SERVER_DEV_MODE=1 HF_HUB_OFFLINE=1 nohup "$VLLM_BIN" serve "$CPU_MODEL" --served-model-name tiny \
  --host 127.0.0.1 --port "$PORT" --load-format dummy --dtype float16 --hf-overrides "$TINY" \
  --generation-config vllm --enforce-eager --max-model-len "$MAX_LEN" --max-num-batched-tokens "$MAX_LEN" \
  --max-num-seqs 16 --block-size 64 --enable-prefix-caching --kv-cache-memory-bytes $((BLOCKS * BLOCK_BYTES)) \
  --enable-prompt-tokens-details --kv-events-config "$EVENTS" >"$DIR/$NAME.log" 2>&1 &
echo $!
