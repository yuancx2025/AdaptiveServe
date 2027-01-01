#!/usr/bin/env bash
# Verification harness for AdaptiveServe: launches a disposable stack, checks
# it, and tears down only what it started. Evidence lives in
# runs/verify/<run-id>/ (gitignored) and survives cleanup.
#
#   .claude/skills/verify/scripts/verify.sh launch            # prints RUN_DIR
#   .claude/skills/verify/scripts/verify.sh doctor  RUN_DIR
#   source RUN_DIR/state.env                                   # MOCK, MOCK_B, GW, GW_DEAD, GW_FLEET, GW_PREFIX, GW_COST, GW_LIMIT, GW_EVENTS urls
#   .claude/skills/verify/scripts/verify.sh metrics RUN_DIR [a|b]   # mockworker counters and queue gauges (default a)
#   .claude/skills/verify/scripts/verify.sh stop-mock  RUN_DIR a|b  # stop one mockworker
#   .claude/skills/verify/scripts/verify.sh start-mock RUN_DIR a|b  # start it again on the same port
#   .claude/skills/verify/scripts/verify.sh cleanup RUN_DIR
#
# The stack:
#   mock A ($MOCK)     TTFT/ITL from VERIFY_TTFT / VERIFY_ITL (default 50ms / 10ms)
#   mock B ($MOCK_B)   TTFT 100ms, ITL 30ms (slower on purpose)
#   $GW                static gateway -> mock A (worker-0)
#   $GW_DEAD           static gateway -> a port nothing listens on (worker-dead)
#   $GW_FLEET          routed gateway -> mock-a and mock-b, least-request, health checks every 200ms
#   $GW_PREFIX         the same with prefix-aware routing and a load gap of 3
#   $GW_COST           the same with cost-aware routing and the default cost model
#   $GW_LIMIT          prefix-aware without a load gap, and at most 4 requests in flight per worker
#   $GW_EVENTS         like $GW_PREFIX, but following the cache events of the mocks; what the index of
#                      $GW_PREFIX and events alone would have said is logged (shadow views)
# Both mocks have a 200-block prefix cache and need 5ms of TTFT per uncached block. They publish their
# cache events on sockets in $EVENTS_DIR, a private directory under /tmp.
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

# set_state KEY VALUE: replaces KEY's line in state.env (portable: no sed -i).
set_state() {
  local file=$RUN_DIR/state.env
  grep -v "^$1=" "$file" >"$file.tmp" || true
  echo "$1=\"$2\"" >>"$file.tmp"
  mv "$file.tmp" "$file"
}

wait_ready() {
  local url=$1 name=$2
  for _ in $(seq 1 100); do
    if curl -fsS "$url" >/dev/null 2>&1; then return 0; fi
    sleep 0.1
  done
  die "$name never answered $url (see logs in $RUN_DIR)"
}

# start_mock a|b: starts that mockworker on its recorded port; prints its PID.
# The log is appended to, so a restart keeps the earlier lines.
start_mock() {
  local which=$1 port ttft itl log
  if [[ $which == a ]]; then
    port=$MOCK_PORT; ttft=$MOCK_TTFT; itl=$MOCK_ITL; log=mock.log
  else
    port=$MOCK_B_PORT; ttft=$MOCK_B_TTFT; itl=$MOCK_B_ITL; log=mock-b.log
  fi
  nohup "$PYTHON" -m mockworker --listen "127.0.0.1:$port" --ttft "$ttft" --itl "$itl" \
    --cache-blocks 200 --prefill-per-block 5ms \
    --kv-events "ipc://$EVENTS_DIR/$which.pub" --kv-events-replay "ipc://$EVENTS_DIR/$which.rep" >/dev/null 2>>"$RUN_DIR/$log" &
  echo $!
}

stop_pid() {
  local pid=$1
  [[ -n "$pid" ]] || return 0
  kill "$pid" 2>/dev/null || true
  for _ in $(seq 1 50); do kill -0 "$pid" 2>/dev/null || return 0; sleep 0.1; done
  kill -9 "$pid" 2>/dev/null || true
}

cmd_launch() {
  if [[ -z "${PYTHON:-}" ]]; then
    uv sync --quiet
    PYTHON=$ROOT/.venv/bin/python
  fi
  RUN_ID=$(date +%Y%m%d-%H%M%S)-$$
  RUN_DIR=$ROOT/runs/verify/$RUN_ID
  mkdir -p "$RUN_DIR"

  # Not in RUN_DIR: the path of a socket can have only about 100 bytes.
  EVENTS_DIR=$(mktemp -d /tmp/kv.XXXXXX)
  MOCK_PORT=$(free_port); MOCK_B_PORT=$(free_port)
  local gw_port dead_port gw_dead_port gw_fleet_port gw_prefix_port gw_cost_port gw_limit_port gw_events_port
  gw_port=$(free_port); dead_port=$(free_port); gw_dead_port=$(free_port); gw_fleet_port=$(free_port)
  gw_prefix_port=$(free_port); gw_cost_port=$(free_port); gw_limit_port=$(free_port); gw_events_port=$(free_port)
  local idle=${VERIFY_IDLE_TIMEOUT:-1s} req=${VERIFY_REQUEST_TIMEOUT:-4s}
  MOCK_TTFT=${VERIFY_TTFT:-50ms}; MOCK_ITL=${VERIFY_ITL:-10ms}
  MOCK_B_TTFT=100ms; MOCK_B_ITL=30ms

  local mock_pid mock_b_pid
  mock_pid=$(start_mock a)
  mock_b_pid=$(start_mock b)
  nohup "$PYTHON" -m gateway --listen "127.0.0.1:$gw_port" --upstream "http://127.0.0.1:$MOCK_PORT" \
    --idle-timeout "$idle" --request-timeout "$req" >/dev/null 2>"$RUN_DIR/gateway.log" &
  local gw_pid=$!
  # Nothing listens on dead_port: this gateway proves the upstream-down path.
  nohup "$PYTHON" -m gateway --listen "127.0.0.1:$gw_dead_port" --upstream "http://127.0.0.1:$dead_port" \
    --worker-id worker-dead >/dev/null 2>"$RUN_DIR/gateway-dead.log" &
  local gw_dead_pid=$!
  nohup "$PYTHON" -m gateway --listen "127.0.0.1:$gw_fleet_port" \
    --worker "mock-a=http://127.0.0.1:$MOCK_PORT" --worker "mock-b=http://127.0.0.1:$MOCK_B_PORT" \
    --policy least-request --health-interval 200ms --health-timeout 200ms --health-fail-threshold 2 \
    --idle-timeout "$idle" --request-timeout "$req" >/dev/null 2>"$RUN_DIR/gateway-fleet.log" &
  local gw_fleet_pid=$!
  nohup "$PYTHON" -m gateway --listen "127.0.0.1:$gw_prefix_port" \
    --worker "mock-a=http://127.0.0.1:$MOCK_PORT" --worker "mock-b=http://127.0.0.1:$MOCK_B_PORT" \
    --policy prefix-aware --prefix-index-bytes 51200 --affinity-load-gap 3 \
    --health-interval 200ms --health-timeout 200ms --health-fail-threshold 2 \
    --idle-timeout "$idle" --request-timeout "$req" >/dev/null 2>"$RUN_DIR/gateway-prefix.log" &
  local gw_prefix_pid=$!
  nohup "$PYTHON" -m gateway --listen "127.0.0.1:$gw_cost_port" \
    --worker "mock-a=http://127.0.0.1:$MOCK_PORT" --worker "mock-b=http://127.0.0.1:$MOCK_B_PORT" \
    --policy cost-aware --prefix-index-bytes 51200 \
    --health-interval 200ms --health-timeout 200ms --health-fail-threshold 2 \
    --idle-timeout "$idle" --request-timeout "$req" >/dev/null 2>"$RUN_DIR/gateway-cost.log" &
  local gw_cost_pid=$!
  # A load gap that is never reached, so only the limit moves a request off its cache.
  nohup "$PYTHON" -m gateway --listen "127.0.0.1:$gw_limit_port" \
    --worker "mock-a=http://127.0.0.1:$MOCK_PORT" --worker "mock-b=http://127.0.0.1:$MOCK_B_PORT" \
    --policy prefix-aware --prefix-index-bytes 51200 --affinity-load-gap 1000 --max-in-flight 4 \
    --health-interval 200ms --health-timeout 200ms --health-fail-threshold 2 \
    --idle-timeout "$idle" --request-timeout "$req" >/dev/null 2>"$RUN_DIR/gateway-limit.log" &
  local gw_limit_pid=$!
  nohup "$PYTHON" -m gateway --listen "127.0.0.1:$gw_events_port" \
    --worker "mock-a=http://127.0.0.1:$MOCK_PORT" --worker "mock-b=http://127.0.0.1:$MOCK_B_PORT" \
    --policy prefix-aware --affinity-load-gap 3 --index-feed events --index-tokenizer mockworker/tokenizer.json \
    --worker-events "mock-a=ipc://$EVENTS_DIR/a.pub,ipc://$EVENTS_DIR/a.rep" \
    --worker-events "mock-b=ipc://$EVENTS_DIR/b.pub,ipc://$EVENTS_DIR/b.rep" \
    --index-shadow none/lru --prefix-index-bytes 51200 --index-shadow events/none \
    --health-interval 200ms --health-timeout 200ms --health-fail-threshold 2 \
    --idle-timeout "$idle" --request-timeout "$req" >/dev/null 2>"$RUN_DIR/gateway-events.log" &
  local gw_events_pid=$!

  cat >"$RUN_DIR/state.env" <<EOF
RUN_DIR="$RUN_DIR"
PYTHON="$PYTHON"
MOCK="http://127.0.0.1:$MOCK_PORT"
MOCK_B="http://127.0.0.1:$MOCK_B_PORT"
GW="http://127.0.0.1:$gw_port"
GW_DEAD="http://127.0.0.1:$gw_dead_port"
GW_FLEET="http://127.0.0.1:$gw_fleet_port"
GW_PREFIX="http://127.0.0.1:$gw_prefix_port"
GW_COST="http://127.0.0.1:$gw_cost_port"
GW_LIMIT="http://127.0.0.1:$gw_limit_port"
GW_EVENTS="http://127.0.0.1:$gw_events_port"
EVENTS_DIR="$EVENTS_DIR"
MOCK_PORT="$MOCK_PORT"
MOCK_B_PORT="$MOCK_B_PORT"
GW_PORT="$gw_port"
GW_DEAD_PORT="$gw_dead_port"
GW_FLEET_PORT="$gw_fleet_port"
GW_PREFIX_PORT="$gw_prefix_port"
GW_COST_PORT="$gw_cost_port"
GW_LIMIT_PORT="$gw_limit_port"
GW_EVENTS_PORT="$gw_events_port"
MOCK_PID="$mock_pid"
MOCK_B_PID="$mock_b_pid"
GW_PID="$gw_pid"
GW_DEAD_PID="$gw_dead_pid"
GW_FLEET_PID="$gw_fleet_pid"
GW_PREFIX_PID="$gw_prefix_pid"
GW_COST_PID="$gw_cost_pid"
GW_LIMIT_PID="$gw_limit_pid"
GW_EVENTS_PID="$gw_events_pid"
MOCK_TTFT="$MOCK_TTFT"
MOCK_ITL="$MOCK_ITL"
MOCK_B_TTFT="$MOCK_B_TTFT"
MOCK_B_ITL="$MOCK_B_ITL"
IDLE_TIMEOUT="$idle"
REQUEST_TIMEOUT="$req"
GIT_REV="$(git rev-parse --short HEAD)$(git diff --quiet && git diff --cached --quiet || echo -dirty)"
EOF

  wait_ready "http://127.0.0.1:$MOCK_PORT/health" mockworker
  wait_ready "http://127.0.0.1:$MOCK_B_PORT/health" mockworker-b
  wait_ready "http://127.0.0.1:$gw_port/healthz" gateway
  wait_ready "http://127.0.0.1:$gw_dead_port/healthz" gateway-dead
  # /readyz: at least one worker passed a health probe.
  wait_ready "http://127.0.0.1:$gw_fleet_port/readyz" gateway-fleet
  wait_ready "http://127.0.0.1:$gw_prefix_port/readyz" gateway-prefix
  wait_ready "http://127.0.0.1:$gw_cost_port/readyz" gateway-cost
  wait_ready "http://127.0.0.1:$gw_limit_port/readyz" gateway-limit
  wait_ready "http://127.0.0.1:$gw_events_port/readyz" gateway-events
  echo "$RUN_DIR"
}

cmd_doctor() {
  load_state "${1:-}"
  local ok=1
  check() { if eval "$2"; then echo "ok   $1"; else echo "FAIL $1"; ok=0; fi; }
  local name pid port
  for name in MOCK MOCK_B GW GW_DEAD GW_FLEET GW_PREFIX GW_COST GW_LIMIT GW_EVENTS; do
    pid=${name}_PID; port=${name}_PORT
    check "$name pid ${!pid} alive" "kill -0 ${!pid} 2>/dev/null"
    check "port ${!port} owned by $name" "lsof -nP -iTCP:${!port} -sTCP:LISTEN -t 2>/dev/null | grep -qx ${!pid}"
  done
  check "mockworker /health 200" "curl -fsS $MOCK/health >/dev/null"
  check "mockworker-b /health 200" "curl -fsS $MOCK_B/health >/dev/null"
  check "gateway /healthz 200" "curl -fsS $GW/healthz >/dev/null"
  check "gateway-fleet: both workers up" \
    "[[ \$(curl -fsS $GW_FLEET/debug/workers | grep -o '\"health\": \"up\"' | wc -l) -eq 2 ]]"
  check "gateway-prefix: both workers up" \
    "[[ \$(curl -fsS $GW_PREFIX/debug/workers | grep -o '\"health\": \"up\"' | wc -l) -eq 2 ]]"
  check "gateway-cost: both workers up" \
    "[[ \$(curl -fsS $GW_COST/debug/workers | grep -o '\"health\": \"up\"' | wc -l) -eq 2 ]]"
  check "gateway-limit: both workers up" \
    "[[ \$(curl -fsS $GW_LIMIT/debug/workers | grep -o '\"health\": \"up\"' | wc -l) -eq 2 ]]"
  check "gateway-events: both workers up and their events trusted" \
    "[[ \$(curl -fsS $GW_EVENTS/debug/workers | grep -oE '\"(health\": \"up\"|trusted\": true)' | wc -l) -eq 4 ]]"
  echo "info rev=$GIT_REV idle_timeout=$IDLE_TIMEOUT request_timeout=$REQUEST_TIMEOUT run_dir=$RUN_DIR"
  [[ $ok == 1 ]] || die "doctor failed: relaunch instead of driving this instance"
}

mock_url() { if [[ ${1:-a} == b ]]; then echo "$MOCK_B"; else echo "$MOCK"; fi; }

cmd_metrics() {
  load_state "${1:-}"
  curl -fsS "$(mock_url "${2:-a}")/metrics" | grep -E '^(mock_requests_total|vllm:num_requests_|vllm:prefix_cache_)'
}

which_mock() {
  [[ ${1:-} == a || ${1:-} == b ]] || die "name the mockworker: a or b"
  echo "$1"
}

cmd_stop_mock() {
  load_state "${1:-}"
  local which pidvar
  which=$(which_mock "${2:-}")
  if [[ $which == a ]]; then pidvar=MOCK_PID; else pidvar=MOCK_B_PID; fi
  stop_pid "${!pidvar}"
  set_state "$pidvar" ""
  echo "stopped mock $which (pid was ${!pidvar:-none})"
}

cmd_start_mock() {
  load_state "${1:-}"
  local which pidvar pid
  which=$(which_mock "${2:-}")
  if [[ $which == a ]]; then pidvar=MOCK_PID; else pidvar=MOCK_B_PID; fi
  if [[ -n "${!pidvar}" ]] && kill -0 "${!pidvar}" 2>/dev/null; then die "mock $which is already running (pid ${!pidvar})"; fi
  pid=$(start_mock "$which")
  set_state "$pidvar" "$pid"
  wait_ready "$(mock_url "$which")/health" "mockworker-$which"
  echo "started mock $which (pid $pid) at $(mock_url "$which")"
}

cmd_cleanup() {
  load_state "${1:-}"
  local pids=("$GW_PID" "$GW_DEAD_PID" "$GW_FLEET_PID" "$GW_PREFIX_PID" "$GW_COST_PID" "$GW_LIMIT_PID" "$GW_EVENTS_PID" "$MOCK_PID" "$MOCK_B_PID")
  for pid in "${pids[@]}"; do [[ -n "$pid" ]] && kill "$pid" 2>/dev/null || true; done
  for pid in "${pids[@]}"; do stop_pid "$pid"; done
  case "${EVENTS_DIR:-}" in /tmp/kv.*) rm -rf -- "$EVENTS_DIR" ;; esac
  echo "stopped pids ${pids[*]}; evidence kept in $RUN_DIR"
}

case "${1:-}" in
  launch) cmd_launch ;;
  doctor) cmd_doctor "${2:-}" ;;
  metrics) cmd_metrics "${2:-}" "${3:-}" ;;
  stop-mock) cmd_stop_mock "${2:-}" "${3:-}" ;;
  start-mock) cmd_start_mock "${2:-}" "${3:-}" ;;
  cleanup) cmd_cleanup "${2:-}" ;;
  *) die "usage: verify.sh launch | doctor RUN_DIR | metrics RUN_DIR [a|b] | stop-mock RUN_DIR a|b | start-mock RUN_DIR a|b | cleanup RUN_DIR" ;;
esac
