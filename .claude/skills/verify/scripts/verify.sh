#!/usr/bin/env bash
# Verification harness for AdaptiveServe: launches a disposable stack
# (mockworker + gateway + a gateway pointed at a dead port), checks it, and
# tears down only what it started. Evidence lives in runs/verify/<run-id>/
# (gitignored) and survives cleanup.
#
#   .claude/skills/verify/scripts/verify.sh launch            # prints RUN_DIR
#   .claude/skills/verify/scripts/verify.sh doctor  RUN_DIR
#   source RUN_DIR/state.env                                   # MOCK, GW, GW_DEAD urls
#   .claude/skills/verify/scripts/verify.sh metrics RUN_DIR    # mockworker counters
#   .claude/skills/verify/scripts/verify.sh cleanup RUN_DIR
#
# Launch tunables (env): VERIFY_IDLE_TIMEOUT (default 1s), VERIFY_REQUEST_TIMEOUT (default 4s),
# VERIFY_TTFT (default 50ms), VERIFY_ITL (default 10ms).
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../../../.." && pwd)
cd "$ROOT"

die() { echo "verify: $*" >&2; exit 1; }

free_port() {
  "$PYTHON" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()'
}

load_state() {
  local run_dir=${1:-}
  [[ -n "$run_dir" && -f "$run_dir/state.env" ]] || die "no state.env in '${run_dir}' (pass the RUN_DIR that launch printed)"
  # shellcheck disable=SC1091
  source "$run_dir/state.env"
}

wait_ready() {
  local url=$1 name=$2
  for _ in $(seq 1 100); do
    if curl -fsS "$url" >/dev/null 2>&1; then return 0; fi
    sleep 0.1
  done
  die "$name never answered $url (see logs in $RUN_DIR)"
}

cmd_launch() {
  if [[ -z "${PYTHON:-}" ]]; then
    uv sync --quiet
    PYTHON=$ROOT/.venv/bin/python
  fi
  RUN_ID=$(date +%Y%m%d-%H%M%S)-$$
  RUN_DIR=$ROOT/runs/verify/$RUN_ID
  mkdir -p "$RUN_DIR"

  local mock_port gw_port dead_port gw_dead_port
  mock_port=$(free_port); gw_port=$(free_port); dead_port=$(free_port); gw_dead_port=$(free_port)
  local idle=${VERIFY_IDLE_TIMEOUT:-1s} req=${VERIFY_REQUEST_TIMEOUT:-4s}
  local ttft=${VERIFY_TTFT:-50ms} itl=${VERIFY_ITL:-10ms}

  nohup "$PYTHON" -m mockworker --listen "127.0.0.1:$mock_port" --ttft "$ttft" --itl "$itl" \
    >/dev/null 2>"$RUN_DIR/mock.log" &
  local mock_pid=$!
  nohup "$PYTHON" -m gateway --listen "127.0.0.1:$gw_port" --upstream "http://127.0.0.1:$mock_port" \
    --idle-timeout "$idle" --request-timeout "$req" >/dev/null 2>"$RUN_DIR/gateway.log" &
  local gw_pid=$!
  # Nothing listens on dead_port: this gateway proves the upstream-down path.
  nohup "$PYTHON" -m gateway --listen "127.0.0.1:$gw_dead_port" --upstream "http://127.0.0.1:$dead_port" \
    --worker-id worker-dead >/dev/null 2>"$RUN_DIR/gateway-dead.log" &
  local gw_dead_pid=$!

  cat >"$RUN_DIR/state.env" <<EOF
RUN_DIR="$RUN_DIR"
MOCK="http://127.0.0.1:$mock_port"
GW="http://127.0.0.1:$gw_port"
GW_DEAD="http://127.0.0.1:$gw_dead_port"
MOCK_PORT="$mock_port"
GW_PORT="$gw_port"
GW_DEAD_PORT="$gw_dead_port"
MOCK_PID="$mock_pid"
GW_PID="$gw_pid"
GW_DEAD_PID="$gw_dead_pid"
IDLE_TIMEOUT="$idle"
REQUEST_TIMEOUT="$req"
GIT_REV="$(git rev-parse --short HEAD)$(git diff --quiet && git diff --cached --quiet || echo -dirty)"
EOF

  wait_ready "http://127.0.0.1:$mock_port/health" mockworker
  wait_ready "http://127.0.0.1:$gw_port/healthz" gateway
  wait_ready "http://127.0.0.1:$gw_dead_port/healthz" gateway-dead
  echo "$RUN_DIR"
}

cmd_doctor() {
  load_state "${1:-}"
  local ok=1
  check() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; ok=0; fi; }
  check "mockworker pid $MOCK_PID alive" "kill -0 $MOCK_PID 2>/dev/null"
  check "gateway pid $GW_PID alive" "kill -0 $GW_PID 2>/dev/null"
  check "gateway-dead pid $GW_DEAD_PID alive" "kill -0 $GW_DEAD_PID 2>/dev/null"
  check "port $MOCK_PORT owned by our mockworker" "lsof -nP -iTCP:$MOCK_PORT -sTCP:LISTEN -t 2>/dev/null | grep -qx $MOCK_PID"
  check "port $GW_PORT owned by our gateway" "lsof -nP -iTCP:$GW_PORT -sTCP:LISTEN -t 2>/dev/null | grep -qx $GW_PID"
  check "port $GW_DEAD_PORT owned by our gateway-dead" "lsof -nP -iTCP:$GW_DEAD_PORT -sTCP:LISTEN -t 2>/dev/null | grep -qx $GW_DEAD_PID"
  check "mockworker /health 200" "curl -fsS $MOCK/health >/dev/null"
  check "gateway /healthz 200" "curl -fsS $GW/healthz >/dev/null"
  echo "info rev=$GIT_REV idle_timeout=$IDLE_TIMEOUT request_timeout=$REQUEST_TIMEOUT run_dir=$RUN_DIR"
  [[ $ok == 1 ]] || die "doctor failed: relaunch instead of driving this instance"
}

cmd_metrics() {
  load_state "${1:-}"
  curl -fsS "$MOCK/metrics" | grep '^mock_requests_total'
}

cmd_cleanup() {
  load_state "${1:-}"
  for pid in "$GW_PID" "$GW_DEAD_PID" "$MOCK_PID"; do
    kill "$pid" 2>/dev/null || true
  done
  for pid in "$GW_PID" "$GW_DEAD_PID" "$MOCK_PID"; do
    for _ in $(seq 1 50); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
    kill -9 "$pid" 2>/dev/null || true
  done
  echo "stopped pids $GW_PID $GW_DEAD_PID $MOCK_PID; evidence kept in $RUN_DIR"
}

case "${1:-}" in
  launch) cmd_launch ;;
  doctor) cmd_doctor "${2:-}" ;;
  metrics) cmd_metrics "${2:-}" ;;
  cleanup) cmd_cleanup "${2:-}" ;;
  *) die "usage: verify.sh launch | doctor RUN_DIR | metrics RUN_DIR | cleanup RUN_DIR" ;;
esac
