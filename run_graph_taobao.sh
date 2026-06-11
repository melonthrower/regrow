#!/usr/bin/env bash
# 图遍历 - 淘宝（服务器端正式目标）
# 用法: ./run_graph_taobao.sh
# 前提:
#   1. AVD 已安装 ARM64/x86 淘宝 APK 并完成登录
#   2. 已保存快照: adb -s emulator-5554 emu avd snapshot save init_state
#   3. export DASHSCOPE_API_KEY=sk-xxxx

set -e
export PYTHONPATH="${PYTHONPATH}:."

PY="${GUIWALK_ANDROID_PYTHON:-python}"

"$PY" gui_rewalk/run_random_walker.py \
    --task_num 1 \
    --vm_provider android \
    --avd_name "${AVD_NAME:-Small_Phone}" \
    --observation_type screenshot \
    --action_space gen_data \
    --model Qwen \
    --model_version qwen3.7-plus \
    --ocr_model_path "OmniParser/weights/icon_detect/model.pt" \
    --exploration_mode graph \
    --app_name taobao \
    --max_graph_states 30 \
    --max_graph_actions 120 \
    --save_node_artifacts \
    --result_dir result_android
