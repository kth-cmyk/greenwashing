$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$bat = Join-Path $root "run_collect.bat"
if (-not (Test-Path $bat)) {
    throw "run_collect.bat not found: $bat"
}
$name = "GreenwashingMonthlyCollect"
$action = "cmd.exe /c `"$bat`""
& schtasks.exe /create /tn $name /tr $action /sc MONTHLY /d 1 /st 03:00 /f | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "schtasks create failed: $LASTEXITCODE"
}
$settings = (Get-ScheduledTask -TaskName $name).Settings
$settings.StartWhenAvailable = $true
$settings.ExecutionTimeLimit = "PT6H"
$settings.MultipleInstances = "IgnoreNew"
$settings.DisallowStartIfOnBatteries = $false
$settings.StopIfGoingOnBatteries = $false
$settings.RunOnlyIfNetworkAvailable = $true
Set-ScheduledTask -TaskName $name -Settings $settings | Out-Null
Get-ScheduledTask -TaskName $name | Format-List TaskName, State
(Get-ScheduledTask -TaskName $name).Triggers | Format-List
