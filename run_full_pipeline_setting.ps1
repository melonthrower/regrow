# Setting 应用完整流程：图探索 → 场景生成 → 在线执行 → 轨迹收集
# 用法: .\run_full_pipeline_setting.ps1

$env:PYTHONPATH = "$env:PYTHONPATH;."
$env:API_KEY = "91dceba0-68b7-4575-b78f-25a52b823171"
$env:API_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"

python gui_rewalk/run_random_walker.py `
    --task_num 1 `
    --vm_provider "vmware" `
    --path_to_vm "C:\Users\Admin\Desktop\GUI agent\GUI-ReWalk\OSWorld\vmware_vm_data\Ubuntu0\Ubuntu0.vmx" `
    --observation_type screenshot `
    --action_space gen_data `
    --model Doubao `
    --model_version doubao-seed-1-8-251228 `
    --ocr_model_path "OmniParser/weights/icon_detect/model.pt" `
    --exploration_mode full_pipeline `
    --app_name setting `
    --max_graph_states 200 `
    --max_graph_actions 1000 `
    --save_node_artifacts `
    --num_scenarios 10 `
    --min_conditional 3 `
    --min_cross_app 0 `
    --skip_frontier_prediction `
    --max_steps_per_scenario 20 `
    --max_explore_steps 8 `
    --use_ark `
    --enable_thinking `
    --force_rerun `
    --result_dir result
