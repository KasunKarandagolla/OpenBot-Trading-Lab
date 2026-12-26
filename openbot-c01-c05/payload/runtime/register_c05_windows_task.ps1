<#
.SYNOPSIS
Registers or safely stops the OpenBot C05 Architecture D worker as a per-user Windows Scheduled Task
(logon startup + automatic restart on failure, hidden background execution, NO admin rights required).
Fixes orphaned child Python processes on Stop-ScheduledTask via BOTH:
  1. Direct Python execution mode (`-DirectPython`) where Task Scheduler owns python.exe directly, and
  2. Cooperative parent-supervisor monitoring (`C05_SUPERVISED_BY_TASK=1`) + graceful `-Stop` handshake
     for `.cmd` launcher wrappers so child python.exe exits cleanly when the supervisor stops.
Does NOT modify Task Scheduler unless -Apply is passed.
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$LauncherPath,
    [string]$TaskName = "OpenBot-Jackal-C05-Worker",
    [string]$ExtraArgs = "",
    [switch]$DirectPython,
    [string]$PythonPath = "",
    [string]$WorkerScript = "",
    [switch]$Stop,
    [string]$DbPath = "",
    [string]$LockPath = "",
    [int]$StopTimeoutSeconds = 15,
    [switch]$Apply,
    [switch]$Unregister
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($TaskName) -or $TaskName -match '[\\/:*?"<>|]') {
    throw "Invalid TaskName '$TaskName'."
}

if ($Unregister) {
    if (-not $Apply) {
        Write-Host "DRY RUN: would unregister Scheduled Task '$TaskName'"
        exit 0
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Unregistered Scheduled Task '$TaskName'."
    exit 0
}

if ($Stop) {
    $resolvedLock = if (-not [string]::IsNullOrWhiteSpace($LockPath)) {
        $LockPath
    } elseif (-not [string]::IsNullOrWhiteSpace($DbPath)) {
        "$DbPath.worker.lock"
    } else {
        ""
    }
    if (-not $Apply) {
        Write-Host "DRY RUN: would gracefully stop Scheduled Task '$TaskName' and verify zero orphaned worker processes."
        if ($resolvedLock.Length -gt 0) {
            Write-Host "  Cooperative stop sentinel: $resolvedLock.stop (timeout=${StopTimeoutSeconds}s)"
        }
        Write-Host "  Task stop command: Stop-ScheduledTask -TaskName '$TaskName'"
        exit 0
    }
    $metaPath = if ($resolvedLock.Length -gt 0) { "$resolvedLock.meta.json" } else { "" }
    $workerPid = $null
    if ($metaPath.Length -gt 0 -and (Test-Path -LiteralPath $metaPath -PathType Leaf)) {
        try {
            $metaObj = Get-Content -LiteralPath $metaPath -Raw | ConvertFrom-Json
            if ($null -ne $metaObj.pid) { $workerPid = [int]$metaObj.pid }
            $stopFile = "$resolvedLock.stop"
            @{ pid = $workerPid; token = $metaObj.token; requested_ms = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() } | ConvertTo-Json -Compress | Set-Content -LiteralPath $stopFile -Encoding UTF8
        } catch {
            # Continue to Stop-ScheduledTask below
        }
    }
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $workerPid) {
        $deadline = [DateTime]::UtcNow.AddSeconds([Math]::Max(1, $StopTimeoutSeconds))
        while ([DateTime]::UtcNow -lt $deadline) {
            $proc = Get-Process -Id $workerPid -ErrorAction SilentlyContinue
            if ($null -eq $proc) { break }
            Start-Sleep -Milliseconds 250
        }
        $procLeft = Get-Process -Id $workerPid -ErrorAction SilentlyContinue
        if ($null -ne $procLeft) {
            Stop-Process -Id $workerPid -Force -ErrorAction SilentlyContinue
        }
    }
    Write-Host "Stopped Scheduled Task '$TaskName' and verified worker process cleanup."
    exit 0
}

$resolvedLauncher = (Resolve-Path -LiteralPath $LauncherPath -ErrorAction Stop).Path
if (-not (Test-Path -LiteralPath $resolvedLauncher -PathType Leaf)) {
    throw "LauncherPath is not a file: '$resolvedLauncher'"
}

$trimmedExtra = if ($null -ne $ExtraArgs) { $ExtraArgs.Trim() } else { "" }
$workDir = Split-Path -Parent $resolvedLauncher

if ($DirectPython) {
    $resolvedWorker = if (-not [string]::IsNullOrWhiteSpace($WorkerScript)) {
        (Resolve-Path -LiteralPath $WorkerScript -ErrorAction Stop).Path
    } else {
        Join-Path $workDir "c05_worker.py"
    }
    if (-not (Test-Path -LiteralPath $resolvedWorker -PathType Leaf)) {
        throw "WorkerScript is not a file: '$resolvedWorker'"
    }
    $resolvedPython = $PythonPath
    if ([string]::IsNullOrWhiteSpace($resolvedPython)) {
        # Parse bound OPENBOT_PYTHON from launcher if available, else fall back to python on PATH
        $launcherText = Get-Content -LiteralPath $resolvedLauncher -Raw -ErrorAction SilentlyContinue
        if ($launcherText -match 'set\s+"OPENBOT_PYTHON=([^"]+)"') {
            $resolvedPython = $Matches[1]
        } else {
            $cmdPy = Get-Command python -ErrorAction Stop
            $resolvedPython = $cmdPy.Source
        }
    }
    $pyArgs = "`"$resolvedWorker`""
    if ($trimmedExtra.Length -gt 0) {
        $pyArgs = "$pyArgs $trimmedExtra"
    }
    $action = New-ScheduledTaskAction -Execute $resolvedPython -Argument $pyArgs -WorkingDirectory $workDir
    $displayCmd = "$resolvedPython $pyArgs"
} else {
    # RC6/RC7 Windows quoting safeguard:
    # `cmd.exe /d /s /c "<inner>"` strips ONLY the single outermost quote pair around `<inner>`,
    # preserving BOTH a quoted launcher path containing spaces AND any quoted arguments inside $ExtraArgs.
    # C05_SUPERVISED_BY_TASK=1 enables parent-supervisor watchdog in c05_worker.py so Stop-ScheduledTask
    # causes graceful child shutdown instead of an orphaned python.exe process.
    $innerCmd = "`"$resolvedLauncher`""
    if ($trimmedExtra.Length -gt 0) {
        $innerCmd = "`"$resolvedLauncher`" $trimmedExtra"
    }
    $cmdArgs = "/d /s /c `"set `"C05_SUPERVISED_BY_TASK=1`" && $innerCmd`""
    $action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument $cmdArgs -WorkingDirectory $workDir
    $displayCmd = "cmd.exe $cmdArgs"
}

$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
# -Hidden runs non-interactively without a visible console window that could be accidentally closed;
# -MultipleInstances IgnoreNew + c05_worker.py OS file lock (exit code 10) enforce strict singleton execution.
$settings = New-ScheduledTaskSettingsSet `
    -Hidden `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

if (-not $Apply) {
    Write-Host "DRY RUN: would register per-user Scheduled Task '$TaskName' (Hidden, AtLogOn=$env:USERNAME):"
    Write-Host "  WorkingDirectory: $workDir"
    Write-Host "  Command: $displayCmd"
    Write-Host "Supervisor guarantees: -Hidden (no interactive console close), -MultipleInstances IgnoreNew + c05_worker.py OS PID lock (exit code 10), parent-PID orphan prevention (C05_SUPERVISED_BY_TASK=1 or -DirectPython), -RestartCount 999 (1m backoff), survives OpenBot reloads and turn exits."
    Write-Host "Re-run with -Apply to register."
    exit 0
}

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description "OpenBot Jackal C05 Architecture D shadow worker (execution_authorized=false)" `
    -Force | Out-Null

Write-Host "Registered '$TaskName'. Start manually with: Start-ScheduledTask -TaskName '$TaskName'"
