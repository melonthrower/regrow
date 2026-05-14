$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$Python = "C:\Users\Admin\miniconda3\envs\guiwalk\python.exe"
$VmPath = "C:\Users\Admin\Desktop\GUI agent\mywork\OSWorld\vmware_vm_data\Ubuntu0\Ubuntu0.vmx"
$Stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$RunLog = "run_full_graph_calculator_then_setting_${Stamp}.log"

$env:PYTHONPATH = ".;OSWorld"
$env:API_KEY = "91dceba0-68b7-4575-b78f-25a52b823171"
$env:API_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"

$MaxStates = "1000"
$MaxActions = "5000"

function Write-RunLog {
    param([Parameter(Mandatory=$true)][string]$Message)
    $Line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  $Message"
    Write-Host $Line
    Add-Content -Path $RunLog -Value $Line
}

if (-not (Test-Path $Python)) {
    throw "Python executable not found: $Python"
}

if (-not (Test-Path $VmPath)) {
    throw "VMX file not found: $VmPath"
}

function Run-GraphTraversal {
    param(
        [Parameter(Mandatory=$true)][string]$AppName,
        [Parameter(Mandatory=$true)][string]$ResultDir
    )

    $StdoutLog = "${ResultDir}_stdout.log"
    $StderrLog = "${ResultDir}_stderr.log"

    Write-RunLog "============================================================"
    Write-RunLog "Starting fresh graph traversal: $AppName"
    Write-RunLog "Result dir: $ResultDir"
    Write-RunLog "Stdout log: $StdoutLog"
    Write-RunLog "Stderr log: $StderrLog"
    Write-RunLog "Limits: max_graph_states=$MaxStates max_graph_actions=$MaxActions"
    Write-RunLog "============================================================"

    $Arguments = @(
        "gui_rewalk/run_random_walker.py",
        "--task_num", "1",
        "--vm_provider", "vmware",
        "--path_to_vm", "`"$VmPath`"",
        "--observation_type", "screenshot",
        "--action_space", "gen_data",
        "--model", "Doubao",
        "--model_version", "doubao-seed-1-8-251228",
        "--ocr_model_path", "OmniParser/weights/icon_detect/model.pt",
        "--exploration_mode", "graph",
        "--app_name", $AppName,
        "--max_graph_states", $MaxStates,
        "--max_graph_actions", $MaxActions,
        "--save_node_artifacts",
        "--use_ark",
        "--enable_thinking",
        "--result_dir", $ResultDir
    )

    $Process = Start-Process `
        -FilePath $Python `
        -ArgumentList $Arguments `
        -WorkingDirectory $Root `
        -RedirectStandardOutput $StdoutLog `
        -RedirectStandardError $StderrLog `
        -WindowStyle Hidden `
        -Wait `
        -PassThru

    $ExitCode = $Process.ExitCode
    Write-RunLog "Finished $AppName with exit code $ExitCode"
    if ($ExitCode -ne 0) {
        throw "Traversal failed for $AppName. See $StdoutLog and $StderrLog."
    }
}

$CalculatorResult = "result_calculator_full_graph_${Stamp}_s1000_a5000"
$SettingResult = "result_setting_full_graph_${Stamp}_s1000_a5000"

Run-GraphTraversal -AppName "calculator" -ResultDir $CalculatorResult
Run-GraphTraversal -AppName "setting" -ResultDir $SettingResult

Write-RunLog "All traversals finished."
Write-RunLog "Calculator result: $CalculatorResult"
Write-RunLog "Settings result:   $SettingResult"
