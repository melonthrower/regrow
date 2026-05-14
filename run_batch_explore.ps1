# 批量探索：依次跑多个应用
# 用法: .\run_batch_explore.ps1
# logs 已在跑，这里从 text editor 开始

$env:PYTHONPATH = "C:\Users\Admin\Desktop\GUI agent\mywork"
$env:API_KEY = "91dceba0-68b7-4575-b78f-25a52b823171"
$env:API_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"

$PYTHON = "C:\Users\Admin\miniconda3\envs\guiwalk\python.exe"
$VM_PATH = "C:\Users\Admin\Desktop\GUI agent\mywork\OSWorld\vmware_vm_data\Ubuntu0\Ubuntu0.vmx"

$apps = @(
    @{ name = "text editor"; dir = "result_texteditor_0426" },
    @{ name = "transmission"; dir = "result_transmission_0426" },
    @{ name = "scanner";      dir = "result_scanner_0426" }
)

foreach ($app in $apps) {
    Write-Host ""
    Write-Host "============================================"
    Write-Host "  Starting: $($app.name)"
    Write-Host "  Result:   $($app.dir)"
    Write-Host "  Time:     $(Get-Date)"
    Write-Host "============================================"
    Write-Host ""

    & $PYTHON gui_rewalk/run_random_walker.py `
        --task_num 1 `
        --vm_provider "vmware" `
        --path_to_vm $VM_PATH `
        --observation_type screenshot `
        --action_space gen_data `
        --model Doubao `
        --model_version doubao-seed-1-8-251228 `
        --ocr_model_path "OmniParser/weights/icon_detect/model.pt" `
        --exploration_mode graph `
        --app_name $app.name `
        --max_graph_states 150 `
        --max_graph_actions 800 `
        --save_node_artifacts `
        --use_ark `
        --enable_thinking `
        --result_dir $app.dir

    Write-Host ""
    Write-Host "  Finished: $($app.name) at $(Get-Date)"
    Write-Host ""
}

Write-Host "All explorations complete!"
