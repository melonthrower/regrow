#!/usr/bin/env bash
# 图遍历 - Android 系统设置（服务器冒烟验证）
# 用法: ./run_graph_android_settings.sh
# 前提: conda 环境 guiwalk-android 已建好，AVD 已创建，模拟器已 headless 启动
#
# DashScope (Qwen) key 从环境变量读取，请先 export：
#   export DASHSCOPE_API_KEY=sk-xxxx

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
    --app_name android_settings \
    --max_graph_states 10 \
    --max_graph_actions 40 \
    --save_node_artifacts \
    --result_dir result_android
