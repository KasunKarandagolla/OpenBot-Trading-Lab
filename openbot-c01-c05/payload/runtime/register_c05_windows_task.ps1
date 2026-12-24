<#
.SYNOPSIS
Registers the OpenBot C05 Architecture D worker as a per-user Windows Scheduled Task
(logon startup + automatic restart on failure, NO administrator rights required).
Mirrors Collector V4's proven standalone supervisor so the worker survives OpenBot
reloads, agent turn exits, and laptop restarts without competing supervisors.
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
$cmdArgs = "/c `"$resolvedLauncher`""
if ($ExtraArgs) {
    $cmdArgs = "/c `"$resolvedLauncher`" $ExtraArgs"
}

$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument $cmdArgs -WorkingDirectory (Split-Path -Parent $resolvedLauncher)
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

if (-not $Apply) {
    Write-Host "DRY RUN: would register per-user Scheduled Task '$TaskName' running:"
    Write-Host "  cmd.exe $cmdArgs"
    Write-Host "Supervisor guarantees: -MultipleInstances IgnoreNew (no duplicate workers), single-instance PID lock in c05_worker.py, survives OpenBot reloads and turn exits."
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
