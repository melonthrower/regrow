# 场景端到端测试脚本
# 用法: .\run_scenario_e2e_test.ps1
#
# 可选参数:
#   --skip_generation   跳过场景生成，使用已有的 scenarios.json
#   --num_scenarios N   生成场景数量（默认 2）

$env:PYTHONPATH = "$env:PYTHONPATH;."
$env:API_KEY = "91dceba0-68b7-4575-b78f-25a52b823171"
$env:API_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"

python test_scenario_e2e.py `
    --vm_path "C:\Users\Admin\Desktop\GUI agent\GUI-ReWalk\OSWorld\vmware_vm_data\Ubuntu0\Ubuntu0.vmx" `
    --graph_path "result/gen_data/Doubao/graphs/0_graph.json" `
    --node_dir "result/gen_data/Doubao/0/nodes" `
    --ocr_model_path "OmniParser/weights/icon_detect/model.pt" `
    --app_name setting `
    --result_dir result/scenario_e2e_test `
    --num_scenarios 2 `
    --max_steps 15 `
    $args
