#!/usr/bin/env bash
# Builds both binaries, starts mockworker + gateway, streams one request
# through the gateway and checks it ends with `data: [DONE]`.
# Used by CI and by `make smoke`. Needs only Go and curl (no GPU).
set -euo pipefail

cd "$(dirname "$0")/.."
MOCK_ADDR=127.0.0.1:18000
GW_ADDR=127.0.0.1:18080
LOG_DIR=$(mktemp -d)

go build -o bin/mockworker ./cmd/mockworker
go build -o bin/gateway ./cmd/gateway

bin/mockworker -listen "$MOCK_ADDR" -ttft 50ms -itl 10ms 2>"$LOG_DIR/mock.log" &
MOCK_PID=$!
bin/gateway -listen "$GW_ADDR" -upstream "http://$MOCK_ADDR" 2>"$LOG_DIR/gateway.log" &
GW_PID=$!
trap 'kill $MOCK_PID $GW_PID 2>/dev/null || true; wait 2>/dev/null || true' EXIT

for _ in $(seq 1 50); do
  if curl -fsS "http://$GW_ADDR/healthz" >/dev/null 2>&1 && curl -fsS "http://$MOCK_ADDR/health" >/dev/null 2>&1; then
    break
  fi
  sleep 0.1
done

OUT=$(curl -fsSN "http://$GW_ADDR/v1/completions" \
  -H 'Content-Type: application/json' \
  -d '{"model":"mock","prompt":"hello","max_tokens":8,"stream":true}')

TOKENS=$(grep -c '"text"' <<<"$OUT" || true)
LAST=$(grep '^data: ' <<<"$OUT" | tail -n 1)

if [[ "$TOKENS" -ne 8 || "$LAST" != "data: [DONE]" ]]; then
  echo "smoke test FAILED: tokens=$TOKENS last=$LAST" >&2
  echo "--- gateway log"; cat "$LOG_DIR/gateway.log" >&2
  echo "--- mock log"; cat "$LOG_DIR/mock.log" >&2
  exit 1
fi
echo "smoke test passed: 8 tokens streamed through the gateway, ended with [DONE]"
