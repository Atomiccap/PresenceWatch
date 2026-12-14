# Install / Status / Uninstall PresenceWatch scheduled task.
# Runs in the current USER interactive session (required for DDC/CI monitor access).
# No admin rights needed. No UAC prompt. Hidden window via pythonw.exe.
# Usage:
#   powershell -ExecutionPolicy Bypass -File "Install-PresenceWatch.ps1"
#   powershell -ExecutionPolicy Bypass -File "Install-PresenceWatch.ps1" -Status
#   powershell -ExecutionPolicy Bypass -File "Install-PresenceWatch.ps1" -Uninstall
#   powershell -ExecutionPolicy Bypass -File "Install-PresenceWatch.ps1" -Stop
#   powershell -ExecutionPolicy Bypass -File "Install-PresenceWatch.ps1" -Start

param(
    [switch]$Status,
    [switch]$Uninstall,
    [switch]$Stop,
    [switch]$Start
)

$ErrorActionPreference = 'Stop'
$taskName = 'PresenceWatch'
$script = Join-Path $PSScriptRoot 'PresenceWatch.py'
$log = Join-Path $PSScriptRoot 'presencewatch.log'

function Find-PythonW {
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    try {
        $exe = & py -3 -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $exe) {
            $candidate = Join-Path (Split-Path $exe -Parent) 'pythonw.exe'
            if (Test-Path $candidate) { return $candidate }
        }
    } catch { }
    $roots = @((Join-Path $env:LOCALAPPDATA 'Programs\Python'), 'C:\Python313', 'C:\Python312', 'C:\Python311', 'C:\Python310')
    foreach ($root in $roots) {
        if (-not (Test-Path $root)) { continue }
        foreach ($dir in (Get-ChildItem -Path $root -Directory -ErrorAction SilentlyContinue)) {
            $candidate = Join-Path $dir.FullName 'pythonw.exe'
            if (Test-Path $candidate) { return $candidate }
        }
    }
    return $null
}

$pyw = Find-PythonW

function Get-WatchProcess {
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -like '*PresenceWatch.py*' }
}

function Show-Status {
    $t = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if (-not $t) {
        Write-Host "Task '$taskName' NOT installed."
    } else {
        Write-Host "=== Task: $taskName ==="
        Write-Host "State: $($t.State)"
        $t.Triggers | ForEach-Object { Write-Host "  Trigger: $($_.CimClass.CimClassName)" }
        $t.Actions | ForEach-Object { Write-Host "  Exec: $($_.Execute) $($_.Arguments)" }
        $t.Principal | ForEach-Object { Write-Host "  RunAs: $($_.UserId) LogonType=$($_.LogonType)" }
        $info = Get-ScheduledTaskInfo -TaskName $taskName -ErrorAction SilentlyContinue
        if ($info) {
            Write-Host "  LastRun: $($info.LastRunTime)"
            Write-Host "  LastResult: $($info.LastTaskResult)"
            Write-Host "  NextRun: $($info.NextRunTime)"
        }
    }
    $p = @(Get-WatchProcess)
    if ($p.Count -gt 0) {
        $p | ForEach-Object { Write-Host "  Running PID=$($_.ProcessId) Cmd=$($_.CommandLine)" }
    } else {
        Write-Host "  Process: not running"
    }
    if (Test-Path $log) {
        Write-Host "=== Last 12 log lines ==="
        Get-Content $log -Tail 12
    }
}

if ($Status) { Show-Status; return }
if ($Uninstall) {
    Disable-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue | Out-Null
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
    Get-WatchProcess | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Show-Status
    Write-Host "PresenceWatch removed."
    return
}
if ($Stop) {
    Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    Get-WatchProcess | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Write-Host "Stopped. Screens are restored by the script on exit."
    return
}
if ($Start) {
    Start-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
    Show-Status
    return
}

# --- install ---
if (-not $pyw -or -not (Test-Path $pyw)) { Write-Host "ERROR: pythonw.exe not found. Install Python 3.9+ and re-run, or set `$pyw manually."; exit 1 }
if (-not (Test-Path $script)) { Write-Host "ERROR: script not found at $script"; exit 1 }
$pyExe = Join-Path (Split-Path $pyw -Parent) 'python.exe'
if (Test-Path $pyExe) {
    & $pyExe -c "import cv2" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "ERROR: opencv is not installed for this Python. Run:"
        Write-Host "  `"$pyExe`" -m pip install `"opencv-python-headless<5`""
        exit 1
    }
}

$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
}

$action = New-ScheduledTaskAction -Execute $pyw -Argument "`"$script`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User ([Security.Principal.WindowsIdentity]::GetCurrent().Name)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Days 3650) -RestartCount 12 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Start-Sleep -Seconds 2
Write-Host "PresenceWatch installed and started."
Show-Status
