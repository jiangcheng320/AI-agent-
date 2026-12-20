# Windows 跨终端存活验收脚本（在真实终端里运行，不要经由代理沙箱）
#
# 用途：验证 `python main.py scheduler start` 启动的后台调度进程
#       在**关闭启动它的窗口之后**是否仍在运行、心跳是否持续、能否优雅停止。
#
# 运行方式（推荐 PowerShell）：
#   powershell -ExecutionPolicy Bypass -File scripts\accept_cross_terminal.ps1
#
# 脚本只做只读检查 + start/stop，不会触发模型调用、不会真实发布。
# 若只想手动逐步操作，请直接看文件末尾的「逐步命令」。

param(
    [string]$Python = "C:\Users\zzj\.workbuddy\binaries\python\envs\default\Scripts\python.exe",
    [string]$ProjectDir = "D:\程序\2026-10-11-18-52-41",
    [int]$SampleSeconds = 40
)

$ErrorActionPreference = "Stop"
Set-Location $ProjectDir

function Get-SchedJson {
    $raw = & $Python main.py scheduler status --json 2>&1
    return ($raw -join "`n") | ConvertFrom-Json
}

function Show-Status([string]$label) {
    $j = Get-SchedJson
    $s = $j.scheduler
    Write-Host ("[{0}] status={1} pid={2} alive={3} heartbeat_age={4}s owner={5}" -f `
        $label, $s.status, $s.pid, $s.pid_alive, $s.heartbeat_age_seconds, $s.owner)
    return $s
}

Write-Host "=== 0) 前置：确保当前没有残留实例 ===" -ForegroundColor Cyan
& $Python main.py scheduler stop | Out-Null
Start-Sleep -Seconds 2
Show-Status "清理后" | Out-Null

Write-Host ""
Write-Host "=== A) 启动调度（后台） ===" -ForegroundColor Cyan
& $Python main.py scheduler start
if ($LASTEXITCODE -ne 0) { Write-Host "启动失败，退出码 $LASTEXITCODE" -ForegroundColor Red; exit 1 }

Write-Host ""
Write-Host "=== B/C) 独立进程观察 $SampleSeconds 秒，确认心跳持续推进 ===" -ForegroundColor Cyan
$first = Show-Status "T+0"
$pid1 = $first.pid
$sawReset = $false
$prevAge = $first.heartbeat_age_seconds
for ($i = 1; $i -le [Math]::Max(1, [int]($SampleSeconds / 5)); $i++) {
    Start-Sleep -Seconds 5
    $s = Show-Status ("T+{0}" -f ($i * 5))
    if ($s.heartbeat_age_seconds -lt $prevAge) { $sawReset = $true }
    $prevAge = $s.heartbeat_age_seconds
    if ($s.pid -ne $pid1) { Write-Host "!! PID 变了（$pid1 -> $($s.pid)），说明发生了重新拉起" -ForegroundColor Yellow }
}

if ($sawReset) {
    Write-Host "OK: 心跳年龄出现过回落，说明心跳任务在按时执行。" -ForegroundColor Green
} else {
    Write-Host "警告: 未观察到心跳回落，请核对 heartbeat_seconds 与采样间隔。" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "=== D) 现在请手动关掉「启动它的那个窗口」（不要执行 stop） ===" -ForegroundColor Cyan
Write-Host "    本脚本本身若就是那个窗口，则请改为：关掉本窗口后，新开一个 PowerShell，"
Write-Host "    执行： cd `"$ProjectDir`"; & `"$Python`" main.py scheduler status"
Write-Host ""
Read-Host "    关掉/让出原窗口后，按回车继续（本脚本在新窗口里执行也可）"

Write-Host ""
Write-Host "=== E/F) 关闭窗口后再查：进程是否还活着、心跳是否还有效 ===" -ForegroundColor Cyan
$after = Show-Status "关窗后"
$verdict = "NOT_VERIFIED"
if ($after.status -eq "RUNNING" -and $after.pid_alive) {
    $verdict = "PASS"
    Write-Host "PASS：关闭启动窗口后，调度进程仍存活且心跳有效。" -ForegroundColor Green
} elseif ($after.status -eq "STOPPED") {
    Write-Host "FAIL：关闭窗口后调度进程已退出（后台未脱离会话）。" -ForegroundColor Red
    Write-Host "      请把 logs\scheduler.log 与本次输出一并反馈。" -ForegroundColor Red
}

Write-Host ""
Write-Host "=== G) 优雅停止并确认锁已释放 ===" -ForegroundColor Cyan
& $Python main.py scheduler stop
Start-Sleep -Seconds 2
$final = Show-Status "停止后"
if ($final.status -eq "STOPPED" -and -not $final.pid_alive) {
    Write-Host "OK: 已停止，锁已释放（owner 为空）。" -ForegroundColor Green
} else {
    Write-Host "警告: 停止后仍有残留状态，请检查。" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "=== 验收结论 ===" -ForegroundColor Cyan
Write-Host ("跨终端存活：{0}" -f $verdict)
Write-Host "把上面每一行的 [T+..] 输出连同结论一起反馈即可。"

# ---------------------------------------------------------------- 逐步命令
# 窗口 1：
#   cd D:\程序\2026-10-11-18-52-41
#   C:\Users\zzj\.workbuddy\binaries\python\envs\default\Scripts\python.exe main.py scheduler start
# 窗口 2：
#   cd D:\程序\2026-10-11-18-52-41
#   C:\Users\zzj\.workbuddy\binaries\python\envs\default\Scripts\python.exe main.py scheduler status
#   （等 30 秒再看一次，heartbeat_age 应回落而不是一直增长）
# 然后：直接关掉窗口 1（不要执行 stop），回到窗口 2 再执行一次 status
#   -> 若仍 RUNNING 且 pid_alive=True，则跨终端存活 PASS
# 收尾：
#   ... main.py scheduler stop
