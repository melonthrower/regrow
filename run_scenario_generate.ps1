# 场景生成测试 - 基于 Calculator 图生成复杂指令
# 只生成指令，不执行（不需要 VM）
# 用法: .\run_scenario_generate.ps1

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
    --exploration_mode scenario `
    --app_name calculator `
    --scenario_graphs "result/gen_data/Doubao/graphs/0_graph.json" `
    --num_scenarios 10 `
    --min_conditional 3 `
    --min_cross_app 0 `
    --skip_frontier_prediction `
    --use_ark `
    --enable_thinking `
    --result_dir result
