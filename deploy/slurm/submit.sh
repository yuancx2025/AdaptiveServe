#!/usr/bin/env bash
# Submit an AdaptiveServe job with a fresh run directory under runs/.
#
#   deploy/slurm/submit.sh deploy/slurm/week1-baseline.sbatch
#   GRES=gpu:rtx_pro_6000:2 deploy/slurm/submit.sh deploy/slurm/some-2gpu-job.sbatch my-run
#
# runs/ is gitignored (raw, unsanitized). Copy results into experiments/raw/
# with benchmarks/sanitize.py before committing anything.
set -euo pipefail

REPO_DIR=$(cd "$(dirname "$0")/../.." && pwd)
SITE_ENV="$REPO_DIR/deploy/slurm/site.env"
[[ -f "$SITE_ENV" ]] || { echo "missing $SITE_ENV (copy site.env.example)" >&2; exit 1; }
# shellcheck disable=SC1090
source "$SITE_ENV"

JOB=${1:?usage: submit.sh JOB.sbatch [run-name]}
NAME=${2:-$(basename "$JOB" .sbatch)}
RUN_DIR="$REPO_DIR/runs/$(date +%Y%m%d-%H%M%S)-$NAME"
mkdir -p "$RUN_DIR"
cp "$JOB" "$RUN_DIR/job.sbatch"   # keep the exact script that ran

# shellcheck disable=SC2054  # the commas belong to --export
ARGS=(--partition="$AS_PARTITION" --gres="${GRES:-$GPU_GRES_1}" --chdir="$RUN_DIR"
      --export=ALL,REPO_DIR="$REPO_DIR",RUN_DIR="$RUN_DIR")
[[ -n "${AS_ACCOUNT:-}" ]] && ARGS+=(--account="$AS_ACCOUNT")

sbatch "${ARGS[@]}" "$JOB"
echo "run dir: $RUN_DIR"
echo "watch:   squeue -u \"\$USER\" -o '%i %T %M %R'"
