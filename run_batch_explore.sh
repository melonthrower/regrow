#!/bin/bash
# 批量探索：Settings 结束后自动依次跑 logs, text editor, transmission, scanner
# 用法: bash run_batch_explore.sh

export PYTHONPATH="C:/Users/Admin/Desktop/GUI agent/mywork"
export API_KEY="91dceba0-68b7-4575-b78f-25a52b823171"
export API_BASE_URL="https://ark.cn-beijing.volces.com/api/v3"

PYTHON="C:/Users/Admin/miniconda3/envs/guiwalk/python.exe"
VM_PATH="C:/Users/Admin/Desktop/GUI agent/mywork/OSWorld/vmware_vm_data/Ubuntu0/Ubuntu0.vmx"

COMMON_ARGS=(
    gui_rewalk/run_random_walker.py
    --task_num 1
    --vm_provider "vmware"
    --path_to_vm "$VM_PATH"
    --observation_type screenshot
    --action_space gen_data
    --model Doubao
    --model_version doubao-seed-1-8-251228
    --ocr_model_path "OmniParser/weights/icon_detect/model.pt"
    --exploration_mode graph
    --max_graph_states 150
    --max_graph_actions 800
    --save_node_artifacts
    --use_ark
    --enable_thinking
)

APPS=("logs" "text editor" "transmission" "scanner")
DIRS=("result_logs_0426" "result_texteditor_0426" "result_transmission_0426" "result_scanner_0426")

for i in "${!APPS[@]}"; do
    app="${APPS[$i]}"
    dir="${DIRS[$i]}"
    echo ""
    echo "============================================"
    echo "  Starting exploration: $app"
    echo "  Result dir: $dir"
    echo "  Time: $(date)"
    echo "============================================"
    echo ""
    "$PYTHON" "${COMMON_ARGS[@]}" --app_name "$app" --result_dir "$dir"
    echo ""
    echo "  Finished: $app at $(date)"
    echo ""
done

echo "All explorations complete!"
