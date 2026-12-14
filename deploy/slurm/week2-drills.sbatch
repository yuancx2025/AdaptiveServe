#!/usr/bin/env bash
#SBATCH --job-name=as-w2-drills
#SBATCH --nodes=1
#SBATCH --cpus-per-task=16
#SBATCH --mem=128G
#SBATCH --time=01:00:00
#SBATCH --output=slurm-%j.out
#
# Week 2 policy separation and failure drills on two real vLLM replicas
# (docs/reports/02-distributed.md). Same bring-up as week2-replicas.sbatch:
#   GRES=$GPU_GRES_2 deploy/slurm/submit.sh deploy/slurm/week2-drills.sbatch
#
# In order:
#   1. Client cancellation at idle: a 2,000-token stream through the gateway,
#      dropped by the client after 2 s. The engine should abort it: see the
#      running gauge in route-samples.csv and the before/after vLLM metrics.
#   2. H1, variable output lengths: round robin vs. least-request at
#      concurrency 32, two rounds in alternating order, same seeds.
#   3. Kill one replica: least-request at 4 requests/s; 20 s in, SIGKILL all of
#      replica-b, then restart it and check that traffic returns to it.
#   4. H2, unequal capacity: replica-b restarted with --max-num-seqs 8, then
#      round robin vs. least-request at concurrency 32, two rounds.
# events.csv is the timeline (kill, GPU memory freed, restarts). Runs named
# drill_* are reported by summarize.py, never rejected. H1 varies the output
# length, so summarize this job without --expect-output-len:
#   python benchmarks/summarize.py <run>/results --routes <run>/routes \
#     --expected-runs <run>/expected-results.csv

source "$REPO_DIR/deploy/slurm/common.sh"
setup_env

BASE_SEED=${SEED:-1}
H1_RANGE_RATIO=${H1_RANGE_RATIO:-0.9}
# Check the flag name with `vllm serve --help` for the pinned vLLM version.
VLLM_ARGS="$VLLM_ARGS --no-enable-prefix-caching"

# Short help lists argument groups in vLLM 0.34; the flag is in full help.
if ! bench_help=$(vllm bench serve --help=all 2>&1); then
  printf '%s\n' "$bench_help" >&2
  exit 1
fi
if [[ $bench_help != *--random-range-ratio* ]]; then
  echo "this vLLM's bench serve has no --random-range-ratio: change the H1 flag" >&2
  exit 1
fi

bringup_replicas
write_manifest --experiment week2-drills --gateway-python "$GATEWAY_PYTHON" \
  --param seed="$BASE_SEED" --param h1_range_ratio="$H1_RANGE_RATIO" --param h2_replica_b_max_num_seqs=8
BOTH=(--worker replica-a="$A" --worker replica-b="$B")

# policy_runs EXPERIMENT [bench args...]: two rounds of round robin vs.
# least-request at concurrency 32, alternating which goes first, one seed per
# round, a fresh gateway per run.
policy_runs() {
  local exp=$1 round pol policy order seg
  shift
  for round in 1 2; do
    if (( round % 2 )); then order="rr lr"; else order="lr rr"; fi
    for pol in $order; do
      if [[ $pol == rr ]]; then policy=round-robin; else policy=least-request; fi
      seg="${exp}_${pol}_r${round}"
      start_gateway "$seg" "${BOTH[@]}" --policy "$policy"
      warm_gateway "$seg"
      SEED=$(( BASE_SEED + round * 1000 )) routed_bench "$seg" \
        --random-input-len 512 --random-output-len 128 --ignore-eos \
        --num-prompts 640 --max-concurrency 32 --request-rate inf "$@" || true
      stop_gateway
    done
  done
}

printf 'name,num_prompts\n' >expected-results.csv
for exp in H1 H2; do
  for round in 1 2; do
    for pol in rr lr; do
      printf '%s_%s_r%s,640\n' "$exp" "$pol" "$round" >>expected-results.csv
    done
  done
done

# 1. Client cancellation at idle.
start_gateway drill_cancel "${BOTH[@]}" --policy least-request
scrape_metrics "$A/metrics" vllm-metrics-drill_cancel-before-a.txt
scrape_metrics "$B/metrics" vllm-metrics-drill_cancel-before-b.txt
route_snapshot drill_cancel-before
mark run_start drill_cancel
cancel_rc=0
curl -sSN --max-time 2 -D cancel-headers.tmp -o cancel-body.tmp "$GW/v1/completions" \
  -H 'Content-Type: application/json' -H 'X-Request-ID: week2-drill-cancel' \
  -d "{\"model\": \"$MODEL\", \"prompt\": \"Hello\", \"max_tokens\": 2000, \"ignore_eos\": true, \"stream\": true}" \
  || cancel_rc=$?
if [[ $cancel_rc != 28 ]] || ! grep -q '^data: {' cancel-body.tmp || grep -q '^data: \[DONE\]' cancel-body.tmp; then
  echo "cancellation drill did not interrupt an active stream (curl exit $cancel_rc)" >&2
  exit 1
fi
mark client_gone "$(tr -d '\r' <cancel-headers.tmp | awk -F': ' 'tolower($1) == "x-worker-id" { print $2 }')"
rm -f cancel-headers.tmp cancel-body.tmp
sleep 5  # a few route samples while the engine drops the request
mark run_end drill_cancel
route_snapshot drill_cancel-after
if ! grep -F '"request_id": "week2-drill-cancel"' gateway-drill_cancel.log | grep -Fq '"outcome": "client_cancelled"'; then
  echo "gateway did not record the drill cancellation" >&2
  exit 1
fi
scrape_metrics "$A/metrics" vllm-metrics-drill_cancel-after-a.txt
scrape_metrics "$B/metrics" vllm-metrics-drill_cancel-after-b.txt
mark vllm_aborted_lines "replica-a=$(grep -c 'Aborted request' vllm-a.log || true) replica-b=$(grep -c 'Aborted request' vllm-b.log || true)"
stop_gateway

# 2. H1: variable output lengths.
policy_runs H1 --random-range-ratio "{\"input\":0,\"output\":$H1_RANGE_RATIO}"

# 3. Kill replica-b under load, then bring it back.
start_gateway drill_kill "${BOTH[@]}" --policy least-request
warm_gateway drill_kill
route_snapshot drill_kill-before
mark run_start drill_kill
SEED=$(( BASE_SEED + 7 )) bench drill_kill "$GW" --random-input-len 512 --random-output-len 128 --ignore-eos \
  --num-prompts 200 --request-rate 4 &
BENCH_PID=$!
sleep 20
mark replica_kill replica-b
stop_replica "$PG_B" "$UUID_B" KILL
mark replica_gone replica-b
wait "$BENCH_PID" || echo "drill_kill: vllm bench exited nonzero" >&2
mark run_end drill_kill
route_snapshot drill_kill-after || true

mark replica_start replica-b
start_vllm "$PORT_B" vllm-b-restart.log "$DEV_B"
PG_B=$STARTED_PID
wait_health "$B/health" 1800
mark replica_healthy replica-b
sleep 5  # two health intervals: the gateway marks replica-b up again
routing_check drill_recovery 4 replica-a replica-b
stop_gateway

# 4. H2: replica-b with half the sequence slots. The later --max-num-seqs wins
# over the one in VLLM_ARGS; replica-b's running gauge in route-samples.csv
# should never go above 8.
mark replica_stop replica-b
stop_replica "$PG_B" "$UUID_B"
mark replica_start replica-b-seqs8
start_vllm "$PORT_B" vllm-b-seqs8.log "$DEV_B" --max-num-seqs 8
PG_B=$STARTED_PID
wait_health "$B/health" 1800
mark replica_healthy replica-b-seqs8
policy_runs H2

scrape_metrics "$A/metrics" vllm-metrics-end-a.txt
scrape_metrics "$B/metrics" vllm-metrics-end-b.txt
finish
