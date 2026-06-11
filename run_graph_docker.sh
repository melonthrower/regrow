#!/usr/bin/env bash
set -euo pipefail

APP_NAME="${1:-setting}"
MAX_GRAPH_STATES="${MAX_GRAPH_STATES:-120}"
MAX_GRAPH_ACTIONS="${MAX_GRAPH_ACTIONS:-1000}"
MODEL="${MODEL:-Doubao}"
MODEL_VERSION="${MODEL_VERSION:-doubao-seed-1-8-251228}"
PYTHON_BIN="${PYTHON_BIN:-/data/shenghonghui/miniconda3/envs/guiwalk/bin/python}"
VM_IMAGE="${VM_IMAGE:-docker_vm_data/Ubuntu.qcow2}"
OCR_MODEL_PATH="${OCR_MODEL_PATH:-OmniParser/weights/icon_detect/model.pt}"
RESULT_DIR="${RESULT_DIR:-result_${APP_NAME// /_}_docker_$(date +%Y%m%d_%H%M%S)}"

if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

if [[ -z "${API_KEY:-}" || -z "${API_BASE_URL:-}" ]]; then
  echo "API_KEY and API_BASE_URL must be set in the environment or .env" >&2
  exit 2
fi

export PYTHONPATH=".:OSWorld"

"${PYTHON_BIN}" gui_rewalk/run_random_walker.py \
  --task_num 1 \
  --vm_provider docker \
  --path_to_vm "${VM_IMAGE}" \
  --observation_type screenshot \
  --action_space gen_data \
  --model "${MODEL}" \
  --model_version "${MODEL_VERSION}" \
  --ocr_model_path "${OCR_MODEL_PATH}" \
  --exploration_mode graph \
  --app_name "${APP_NAME}" \
  --max_graph_states "${MAX_GRAPH_STATES}" \
  --max_graph_actions "${MAX_GRAPH_ACTIONS}" \
  --save_node_artifacts \
  --use_ark \
  --enable_thinking \
  --result_dir "${RESULT_DIR}"
