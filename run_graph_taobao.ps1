# 图遍历 - 淘宝（Android 端正式目标）
# 用法: .\run_graph_taobao.ps1
# 前提:
#   1. AVD 已安装 ARM64 淘宝 APK 并完成登录
#   2. 已保存快照: adb -s emulator-5554 emu avd snapshot save init_state
#      （回溯/重置会回到该快照）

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
    --app_name taobao `
    --max_graph_states 30 `
    --max_graph_actions 120 `
    --save_node_artifacts `
    --result_dir result_android
