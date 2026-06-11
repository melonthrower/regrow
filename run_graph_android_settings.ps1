# 图遍历 - Android 系统设置（冒烟验证用）
# 用法: .\run_graph_android_settings.ps1
# 前提: 已创建 AVD（默认 Small_Phone），conda 环境 guiwalk-android 已装好依赖

$env:PYTHONPATH = "$env:PYTHONPATH;."

& "C:\Users\Admin\miniconda3\envs\guiwalk-android\python.exe" gui_rewalk/run_random_walker.py `
    --task_num 1 `
    --vm_provider "android" `
    --avd_name "Small_Phone" `
    --observation_type screenshot `
    --action_space gen_data `
    --model Qwen `
    --model_version qwen3.7-plus `
    --ocr_model_path "OmniParser/weights/icon_detect/model.pt" `
    --exploration_mode graph `
    --app_name android_settings `
    --max_graph_states 10 `
    --max_graph_actions 40 `
    --save_node_artifacts `
    --result_dir result_android
