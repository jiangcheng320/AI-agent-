# Windows cross-terminal READ-ONLY acceptance script (safe version).
#
# Unlike accept_cross_terminal.ps1, this script is READ-ONLY:
#   * never calls scheduler start/stop, never spawns any background process,
#     never touches account/credential/database/business config, never deletes
#     lock files, never fakes liveness.
#   * it verifies "two terminals see the same project state" (engineering
#     visibility), NOT "scheduler survives across terminals". The latter is a
#     runtime acceptance that must be run separately under a lawful environment
#     (see V331_TASK21_SAFE_CROSS_TERMINAL_GUIDE.md section 5).
#
# Usage (run in a SECOND Windows PowerShell terminal, not via a proxy sandbox):
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\accept_cross_terminal_readonly.ps1
#
# Output: structured PASS / FAIL / UNVERIFIED / NOT_STARTED (one line each + summary JSON).
#
# NOTE: this file is intentionally ASCII-only to avoid GBK/UTF-8 encoding issues
# under Windows PowerShell 5.1 (which parses BOM-less .ps1 as ANSI).

param(
    [string]$Python = "C:\Users\zzj\.workbuddy\binaries\python\envs\default\Scripts\python.exe",
    [string]$ProjectDir = ""
)

# Resolve project dir: default to the parent of this script's directory
# (script lives in <project>/scripts/), which avoids hard-coding a non-ASCII
# path into a BOM-less .ps1 that PowerShell 5.1 would mis-decode as ANSI/GBK.
if (-not $ProjectDir) {
    $ProjectDir = (Split-Path -Parent $PSScriptRoot)
}
$ProjectDir = (Resolve-Path -LiteralPath $ProjectDir).Path

$ErrorActionPreference = "Continue"
$results = New-Object System.Collections.Generic.List[object]

function Add-Result {
    param([string]$Id, [string]$Item, [string]$Verdict, [string]$Detail)
    $results.Add([pscustomobject]@{
        id = $Id; item = $Item; verdict = $Verdict; detail = $Detail
    })
    $color = switch ($Verdict) {
        "PASS"   { "Green" }
        "FAIL"   { "Red" }
        default  { "Yellow" }
    }
    Write-Host ("[{0}] {1} : {2}" -f $Verdict, $Item, $Detail) -ForegroundColor $color
}

Write-Host "=== Cross-terminal READ-ONLY visibility check (safe) ===" -ForegroundColor Cyan
Write-Host ("ProjectDir : {0}" -f $ProjectDir)
Write-Host ("Python     : {0}" -f $Python)
Write-Host "This script does NOT start any scheduler / publisher / background service."
Write-Host ""

# 1. project dir visible
if (Test-Path $ProjectDir) {
    Add-Result "C01" "project dir visible" "PASS" "dir exists"
} else {
    Add-Result "C01" "project dir visible" "FAIL" "dir missing: $ProjectDir"
}

# 2. config readable
$cfg = Join-Path $ProjectDir "config.yaml"
if (Test-Path $cfg) {
    Add-Result "C02" "config.yaml readable" "PASS" "file exists"
} else {
    Add-Result "C02" "config.yaml readable" "FAIL" "file missing: $cfg"
}

# 3. main entry present
$mainpy = Join-Path $ProjectDir "main.py"
if (Test-Path $mainpy) {
    Add-Result "C03" "main.py present" "PASS" "file exists"
} else {
    Add-Result "C03" "main.py present" "FAIL" "file missing: $mainpy"
}

# 4. python interpreter present
if (Test-Path $Python) {
    Add-Result "C04" "python interpreter present" "PASS" "file exists"
} else {
    Add-Result "C04" "python interpreter present" "FAIL" "file missing: $Python"
}

# 5. read config key items (read-only parse; no write, no modify)
$appMode = "UNKNOWN"
$pubEnabled = "UNKNOWN"
$schedEnabled = "UNKNOWN"
try {
    $rawCfg = Get-Content $cfg -Raw -ErrorAction Stop
    if ($rawCfg -match '(?m)^\s*mode:\s*(\S+)') { $appMode = $Matches[1] }
    if ($rawCfg -match '(?m)^publisher:[^\r\n]*\r?\n\s*enabled:\s*(\S+)') { $pubEnabled = $Matches[1] }
    # scheduler.enabled: take the 300 chars after 'scheduler:' then find the
    # first 'enabled:' within it (avoids the collector/source 'enabled' keys).
    $si = $rawCfg.IndexOf('scheduler:')
    if ($si -ge 0) {
        $schedSeg = $rawCfg.Substring($si, [Math]::Min(300, $rawCfg.Length - $si))
        if ($schedSeg -match 'enabled:\s*(\S+)') { $schedEnabled = $Matches[1] }
    }
    Add-Result "C05" "config key parse" "PASS" ("mode={0} publisher.enabled={1} scheduler.enabled={2}" -f $appMode, $pubEnabled, $schedEnabled)
} catch {
    Add-Result "C05" "config key parse" "FAIL" ("parse failed: {0}" -f $_.Exception.Message)
}

# 6. db / log dir visibility (existence only; no write, no delete)
$db = Join-Path $ProjectDir "data\tasks.db"
$logdir = Join-Path $ProjectDir "logs"
if (Test-Path $db) {
    Add-Result "C06" "task db visible" "PASS" "data\tasks.db exists"
} else {
    Add-Result "C06" "task db visible" "UNVERIFIED" "data\tasks.db missing (may not be initialized; not a failure)"
}
if (Test-Path $logdir) {
    Add-Result "C07" "log dir visible" "PASS" "logs\ exists"
} else {
    Add-Result "C07" "log dir visible" "UNVERIFIED" "logs\ missing"
}

# 7. read real scheduler state via READ-ONLY command (status is read-only: init_db + read; no Popen, no lock write)
#    Use substring extraction instead of ConvertFrom-Json, because PowerShell 5.1
#    mis-decodes UTF-8 stdout as ANSI/GBK and corrupts the JSON string.
$statusVerdict = "UNVERIFIED"
$statusDetail = "scheduler status not executed"
try {
    $raw = & $Python main.py scheduler status --json 2>$null
    $jsonText = ($raw -join "`n")
    $running = $false
    $statusField = ""
    $publishedField = ""
    # extract "running": true/false from the scheduler block
    if ($jsonText -match '"running"\s*:\s*(true|false)') { $running = ($Matches[1] -eq 'true') }
    # extract "status": "..." from the scheduler block (first occurrence)
    if ($jsonText -match '"status"\s*:\s*"([^"]+)"') { $statusField = $Matches[1] }
    # extract "published": N (total published counter)
    if ($jsonText -match '"published"\s*:\s*(\d+)') { $publishedField = $Matches[1] }
    if ($statusField -eq "") {
        $statusVerdict = "UNVERIFIED"
        $statusDetail = "could not parse status field from scheduler status output"
    } elseif ($running -eq $false -or $statusField -eq "STOPPED") {
        $statusVerdict = "NOT_STARTED"
        $statusDetail = "scheduler not started (status=$statusField running=$running); matches scheduler.enabled=false expectation"
    } else {
        $statusVerdict = "PASS"
        $statusDetail = "scheduler instance running (status=$statusField); note: this only proves an instance exists, NOT cross-terminal survival"
    }
    Add-Result "C08" "scheduler status read (read-only)" $statusVerdict $statusDetail
    Add-Result "C09" "enabled vs state consistency" "UNVERIFIED" ("config scheduler.enabled={0}, runtime status={1} running={2} published={3}" -f $schedEnabled, $statusField, $running, $publishedField)
} catch {
    Add-Result "C08" "scheduler status read (read-only)" "FAIL" ("execution failed: {0}" -f $_.Exception.Message)
}

# 8. log readable (read tail only; no write, no delete)
$schedLog = Join-Path $logdir "scheduler.log"
if (Test-Path $schedLog) {
    try {
        $tail = Get-Content $schedLog -Tail 1 -ErrorAction Stop
        Add-Result "C10" "scheduler log readable" "PASS" ("readable, last line: {0}" -f ($tail -replace '\s+', ' '))
    } catch {
        Add-Result "C10" "scheduler log readable" "FAIL" ("read failed: {0}" -f $_.Exception.Message)
    }
} else {
    Add-Result "C10" "scheduler log readable" "NOT_STARTED" "logs\scheduler.log missing (scheduler never started; expected)"
}

# 9. summary
Write-Host ""
Write-Host "=== Summary ===" -ForegroundColor Cyan
$pass = @($results | Where-Object { $_.verdict -eq "PASS" }).Count
$fail = @($results | Where-Object { $_.verdict -eq "FAIL" }).Count
$unv  = @($results | Where-Object { $_.verdict -eq "UNVERIFIED" }).Count
$ns   = @($results | Where-Object { $_.verdict -eq "NOT_STARTED" }).Count
Write-Host ("PASS={0}  FAIL={1}  UNVERIFIED={2}  NOT_STARTED={3}" -f $pass, $fail, $unv, $ns)

$summary = [pscustomobject]@{
    tool = "accept_cross_terminal_readonly.ps1"
    purpose = "cross-terminal read-only visibility check (NOT a scheduler liveness test)"
    ran_at = (Get-Date).ToString("o")
    project_dir = $ProjectDir
    python = $Python
    config = [pscustomobject]@{ mode = $appMode; publisher_enabled = $pubEnabled; scheduler_enabled = $schedEnabled }
    counts = [pscustomobject]@{ pass = $pass; fail = $fail; unverified = $unv; not_started = $ns }
    results = $results
}
$outPath = Join-Path $ProjectDir "reports\v331_task21_readonly_check.json"
try {
    $summary | ConvertTo-Json -Depth 5 | Out-File -FilePath $outPath -Encoding UTF8
    Write-Host ("read-only check result written to: {0}" -f $outPath) -ForegroundColor Cyan
} catch {
    Write-Host ("failed to write result JSON: {0}" -f $_.Exception.Message) -ForegroundColor Yellow
}

Write-Host ""
Write-Host "IMPORTANT: NOT_STARTED means 'scheduler was never started', which matches the"
Write-Host "           current safety config and is NOT a failure. Real cross-terminal"
Write-Host "           scheduler survival must be accepted separately under a lawful environment."
Write-Host "Please return this script's full output (from the second terminal) together with terminal A's read-only output."
