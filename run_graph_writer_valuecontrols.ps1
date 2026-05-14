param(
    [string]$ResultDir = ("result_writer_valuecontrols_" + (Get-Date -Format "yyyyMMdd_HHmmss"))
)

$ErrorActionPreference = "Stop"
$env:PYTHONPATH = ".;OSWorld"
$env:API_KEY = "91dceba0-68b7-4575-b78f-25a52b823171"
$env:API_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"

& "C:\Users\Admin\miniconda3\envs\guiwalk\python.exe" "gui_rewalk/run_random_walker.py" `
    --task_num 1 `
    --vm_provider vmware `
    --path_to_vm "C:\Users\Admin\Desktop\GUI agent\mywork\OSWorld\vmware_vm_data\Ubuntu0\Ubuntu0.vmx" `
    --observation_type screenshot `
    --action_space gen_data `
    --model Doubao `
    --model_version doubao-seed-1-8-251228 `
    --ocr_model_path "OmniParser/weights/icon_detect/model.pt" `
    --exploration_mode graph `
    --app_name "LibreOffice writer" `
    --max_graph_states 1000 `
    --max_graph_actions 5000 `
    --save_node_artifacts `
    --use_ark `
    --enable_thinking `
    --result_dir $ResultDir
