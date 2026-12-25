<#
.SYNOPSIS
Registers the OpenBot C05 Architecture D worker as a per-user Windows Scheduled Task
(logon startup + automatic restart on failure, hidden background execution, NO admin rights required).
Mirrors Collector V4's proven standalone supervisor so the worker survives OpenBot
reloads, agent turn exits, and laptop restarts without competing supervisors or interactive-console closes.
Does NOT register anything unless -Apply is passed.
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$LauncherPath,
    [string]$TaskName = "OpenBot-Jackal-C05-Worker",
    [string]$ExtraArgs = "",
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

$resolvedLauncher = (Resolve-Path -LiteralPath $LauncherPath -ErrorAction Stop).Path
if (-not (Test-Path -LiteralPath $resolvedLauncher -PathType Leaf)) {
    throw "LauncherPath is not a file: '$resolvedLauncher'"
}

# RC6 Windows quoting safeguard:
# `cmd.exe /d /s /c "<inner>"` strips ONLY the single outermost quote pair around `<inner>`,
# preserving BOTH a quoted launcher path containing spaces AND any quoted arguments inside $ExtraArgs
# (e.g. `--db "C:\Path With Spaces\c05.sqlite3"`). `/d` disables AutoRun registry side-effects.
$trimmedExtra = if ($null -ne $ExtraArgs) { $ExtraArgs.Trim() } else { "" }
$innerCmd = "`"$resolvedLauncher`""
if ($trimmedExtra.Length -gt 0) {
    $innerCmd = "`"$resolvedLauncher`" $trimmedExtra"
}
$cmdArgs = "/d /s /c `"$innerCmd`""
$workDir = Split-Path -Parent $resolvedLauncher

$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument $cmdArgs -WorkingDirectory $workDir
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
    Write-Host "  Command: cmd.exe $cmdArgs"
    Write-Host "Supervisor guarantees: -Hidden (no interactive console close), -MultipleInstances IgnoreNew + c05_worker.py OS PID lock (exit code 10), -RestartCount 999 (1m backoff), survives OpenBot reloads and turn exits."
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
