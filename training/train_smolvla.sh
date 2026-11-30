#!/usr/bin/env bash
# Fine-tune SmolVLA (lerobot/smolvla_base) on a local peg-in-hole LeRobot dataset.
#
#   New run:   training/train_smolvla.sh <dataset_dir> <run_name> [extra lerobot-train args]
#   Resume:    training/train_smolvla.sh --resume <run_name>
#
# Examples:
#   training/train_smolvla.sh ~/vla_data/lerobot_datasets/peg_in_hole peg_v1
#   STEPS=200 SAVE_FREQ=100 training/train_smolvla.sh ~/vla_data/lerobot_datasets/peg_in_hole_test3_eevel smoke
#   training/train_smolvla.sh --resume peg_v1
#
# Settings (environment variables, defaults below):
#   BATCH       batch size                      (16 fits: ~4.6 GB on the RTX 5060 Ti, ~5.6 GB on the 12 GB RTX 3060)
#   STEPS       training steps                  (20000)
#   SAVE_FREQ   checkpoint every N steps        (2000)
#   LOG_FREQ    print loss every N steps        (50)
#   EVAL_SPLIT  fraction of episodes held out   (0.1; use 0 for datasets with < 10 episodes)
#   WORKERS     data loader processes           (4)
#   WANDB       true = log to Weights & Biases  (false; one-time setup: wandb login)
#               only metrics + config are uploaded, no checkpoints (disable_artifact) and no data
#   WANDB_PROJECT  W&B project name             (kinova_peg_in_hole)
#   RUNS_DIR    where runs are written          (~/vla_data/runs)
set -euo pipefail

BIN=~/miniconda3/envs/lerobot/bin           # lerobot conda env (no 'conda activate' needed)
RUNS_DIR=${RUNS_DIR:-~/vla_data/runs}
BATCH=${BATCH:-16}
STEPS=${STEPS:-20000}
SAVE_FREQ=${SAVE_FREQ:-2000}
LOG_FREQ=${LOG_FREQ:-50}
EVAL_SPLIT=${EVAL_SPLIT:-0.1}
WORKERS=${WORKERS:-4}
WANDB=${WANDB:-false}
WANDB_PROJECT=${WANDB_PROJECT:-kinova_peg_in_hole}

# Our cameras -> the camera slots smolvla_base was pretrained with (camera1..3).
RENAME='{"observation.images.wrist": "observation.images.camera1", "observation.images.global": "observation.images.camera2"}'

# Console output (loss, grad norm, lr, speed) is also saved to $RUNS_DIR/<run_name>.log
# (next to the run folder: lerobot-train refuses to start if the run folder already exists).
# Plot it any time, also while training:  training/plot_metrics.py <run_name>
start_log() { mkdir -p "$RUNS_DIR"; exec > >(tee -a "$RUNS_DIR/$1.log") 2>&1; }

if [[ "${1:-}" == "--resume" ]]; then
    RUN_DIR="$RUNS_DIR/${2:?run name missing}"
    CFG="$RUN_DIR/checkpoints/last/pretrained_model/train_config.json"
    [[ -f "$CFG" ]] || { echo "no checkpoint: $CFG"; exit 1; }
    start_log "$2"
    echo "=== resuming $RUN_DIR"
    exec "$BIN/lerobot-train" --config_path="$CFG" --resume=true "${@:3}"
fi

DATASET=$(realpath "${1:?usage: $0 <dataset_dir> <run_name> [extra args]}")
RUN_NAME=${2:?run name missing}
RUN_DIR="$RUNS_DIR/$RUN_NAME"
[[ -f "$DATASET/meta/info.json" ]] || { echo "not a LeRobot dataset: $DATASET"; exit 1; }
[[ -e "$RUN_DIR" ]] && { echo "$RUN_DIR exists: pick a new run name or use --resume"; exit 1; }
start_log "$RUN_NAME"

echo "=== dataset $DATASET"
echo "=== run     $RUN_DIR  (batch $BATCH, steps $STEPS, eval_split $EVAL_SPLIT)"
exec "$BIN/lerobot-train" \
    --policy.path=lerobot/smolvla_base \
    --policy.device=cuda \
    --policy.push_to_hub=false \
    --dataset.repo_id="local/$(basename "$DATASET")" \
    --dataset.root="$DATASET" \
    --dataset.eval_split="$EVAL_SPLIT" \
    --rename_map="$RENAME" \
    --batch_size="$BATCH" \
    --steps="$STEPS" \
    --save_freq="$SAVE_FREQ" \
    --log_freq="$LOG_FREQ" \
    --num_workers="$WORKERS" \
    --output_dir="$RUN_DIR" \
    --job_name="$RUN_NAME" \
    --wandb.enable="$WANDB" \
    --wandb.project="$WANDB_PROJECT" \
    --wandb.disable_artifact=true \
    "${@:3}"
