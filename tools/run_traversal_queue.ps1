param(
    [int]$InitialPid = 0,
    [string]$InitialApp = "",
    [string]$InitialResultDir = "",
    [string[]]$Apps = @(),
    [int]$IntervalSeconds = 900,
    [int]$MaxGraphStates = 120,
    [int]$MaxGraphActions = 1000,
    [string]$MonitorLog = "TRAVERSAL_MONITOR_20260516.md"
)

$ErrorActionPreference = "Continue"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..")
$Python = "C:\Users\Admin\miniconda3\envs\guiwalk\python.exe"
$VmPath = Join-Path $Root "OSWorld\vmware_vm_data\Ubuntu0\Ubuntu0.vmx"
$ModelVersion = "doubao-seed-1-8-251228"
$ApiBase = "https://ark.cn-beijing.volces.com/api/v3"

function Get-EnvValue {
    param([string]$Name)
    $value = [Environment]::GetEnvironmentVariable($Name, "Process")
    if ($value) {
        return $value
    }
    $envFile = Join-Path $Root ".env"
    if (Test-Path $envFile) {
        $line = Get-Content $envFile | Where-Object { $_ -match "^\s*$Name\s*=" } | Select-Object -First 1
        if ($line) {
            return (($line -replace "^\s*$Name\s*=", "").Trim().Trim('"').Trim("'"))
        }
    }
    return ""
}

function Add-MonitorLine {
    param([string]$Text)
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path (Join-Path $Root $MonitorLog) -Value "- $ts, $Text" -Encoding UTF8
}

function Get-RunSummary {
    param([string]$ResultDir, [string]$Stdout, [string]$Stderr)
    $lines = @()
    if (Test-Path (Join-Path $Root $Stdout)) {
        $patterns = ">>> Step|WARNING|ERROR|Action mismatch|failed|unreachable|offscreen|dangerous|Exploration finished|Graph exploration done|BFS exploration complete"
        $hits = Select-String -Path (Join-Path $Root $Stdout) -Pattern $patterns -CaseSensitive:$false | Select-Object -Last 12
        foreach ($hit in $hits) {
            $line = ($hit.Line -replace "`e\[[0-9;]*m", "") -replace "\s+", " "
            $lines += "stdout:$($hit.LineNumber): $line"
        }
    }
    if (Test-Path (Join-Path $Root $Stderr)) {
        $err = Get-Content (Join-Path $Root $Stderr) -Tail 12
        foreach ($line in $err) {
            if ($line.Trim()) {
                $lines += "stderr: $line"
            }
        }
    }
    $nodeIndex = Join-Path $Root "$ResultDir\gen_data\Doubao\0\nodes\node_index.json"
    $transitions = Join-Path $Root "$ResultDir\gen_data\Doubao\0\nodes\transitions.ndjson"
    if (Test-Path $nodeIndex) {
        try {
            $json = Get-Content $nodeIndex -Raw | ConvertFrom-Json
            if ($json.PSObject.Properties.Name -contains "states") {
                $lines += "artifact: node_index states=$($json.states.Count)"
            } elseif ($json -is [array]) {
                $lines += "artifact: node_index entries=$($json.Count)"
            }
        } catch {
            $lines += "artifact: node_index parse failed"
        }
    }
    if (Test-Path $transitions) {
        try {
            $edgeCount = (Get-Content $transitions | Measure-Object -Line).Lines
            $lines += "artifact: transitions=$edgeCount"
        } catch {}
    }
    if ($lines.Count -eq 0) {
        return "no log/artifact signal yet"
    }
    return ($lines -join " | ")
}

function Wait-And-Monitor {
    param(
        [int]$ProcessId,
        [string]$App,
        [string]$ResultDir,
        [string]$Stdout,
        [string]$Stderr
    )
    Add-MonitorLine "$App started/attached. pid=$ProcessId result=$ResultDir"
    while ($true) {
        $proc = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
        $summary = Get-RunSummary -ResultDir $ResultDir -Stdout $Stdout -Stderr $Stderr
        if ($proc) {
            Add-MonitorLine "$App still running. $summary"
            Start-Sleep -Seconds $IntervalSeconds
        } else {
            Add-MonitorLine "$App finished or process exited. $summary"
            break
        }
    }
}

function Start-AppTraversal {
    param([string]$App)
    $ts = Get-Date -Format "yyyyMMdd_HHmmss"
    $safe = ($App.ToLower() -replace "[^a-z0-9]+", "_").Trim("_")
    $result = "result_${safe}_queue_$ts"
    $stdout = "${result}_stdout.log"
    $stderr = "${result}_stderr.log"
    $apiKey = Get-EnvValue -Name "API_KEY"
    if (-not $apiKey) {
        Add-MonitorLine "$App not started: API_KEY missing from process environment and .env"
        return
    }
    $cmd = "`$env:PYTHONPATH='.;OSWorld'; `$env:API_KEY='$apiKey'; `$env:API_BASE_URL='$ApiBase'; & '$Python' 'gui_rewalk/run_random_walker.py' --task_num 1 --vm_provider vmware --path_to_vm '$VmPath' --observation_type screenshot --action_space gen_data --model Doubao --model_version $ModelVersion --ocr_model_path 'OmniParser/weights/icon_detect/model.pt' --exploration_mode graph --app_name '$App' --max_graph_states $MaxGraphStates --max_graph_actions $MaxGraphActions --save_node_artifacts --use_ark --enable_thinking --result_dir '$result'"
    $p = Start-Process -FilePath "C:\WINDOWS\System32\WindowsPowerShell\v1.0\powershell.exe" -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $cmd) -WorkingDirectory $Root -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru
    Wait-And-Monitor -ProcessId $p.Id -App $App -ResultDir $result -Stdout $stdout -Stderr $stderr
}

Add-MonitorLine "Queue monitor started. interval=${IntervalSeconds}s apps=$($Apps -join ', ')"
if ($InitialPid -gt 0 -and $InitialApp -and $InitialResultDir) {
    Wait-And-Monitor -ProcessId $InitialPid -App $InitialApp -ResultDir $InitialResultDir -Stdout "${InitialResultDir}_stdout.log" -Stderr "${InitialResultDir}_stderr.log"
}

foreach ($app in $Apps) {
    Start-AppTraversal -App $app
}

Add-MonitorLine "Queue monitor finished."
