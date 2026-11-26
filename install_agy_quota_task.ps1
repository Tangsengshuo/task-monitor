# Author: Task Monitor contributors
# Register the daily triggers for the signed-in user's Windows session.
[CmdletBinding()]
param([switch]$Uninstall)

$ErrorActionPreference = 'Stop'
$taskName = 'TaskMonitor-Gemini-5h-Trigger'
if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    }
    return
}
$old = Get-ScheduledTask -TaskName 'Antigravity-Gemini-5h-Trigger' -ErrorAction SilentlyContinue
if ($old -and $old.State -ne 'Disabled') {
    throw 'The previous Gemini quota trigger is active. Disable it before registering the public version.'
}
$scriptPath = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'agy_quota_trigger.py')).Path
$pythonw = Join-Path $PSScriptRoot '.venv/Scripts/pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonw)) { throw "Missing $pythonw" }

$action = New-ScheduledTaskAction -Execute $pythonw -Argument ('-X utf8 "{0}" run' -f $scriptPath) -WorkingDirectory $PSScriptRoot
$beijing = [datetimeoffset]::UtcNow.ToOffset([timespan]::FromHours(8))
$triggers = foreach ($hour in 8, 13, 18, 23) {
    $trigger = New-ScheduledTaskTrigger -Daily -At ([datetime]::Today.AddHours($hour))
    $first = $beijing.Date.AddHours($hour)
    if ($first -le $beijing.DateTime) { $first = $first.AddDays(1) }
    $trigger.StartBoundary = $first.ToString("yyyy-MM-dd'T'HH:mm:ss") + '+08:00'
    $trigger
}
$account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances Parallel -WakeToRun -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 6)
$task = New-ScheduledTask -Action $action -Trigger $triggers -Settings $settings -Principal $principal -Description 'Check the Gemini 5-hour quota and send one background CLI request per Beijing time slot.'
$task.Author = 'Task Monitor contributors'
Register-ScheduledTask -TaskName $taskName -InputObject $task -Force | Select-Object TaskName, State
Get-ScheduledTaskInfo -TaskName $taskName | Select-Object NextRunTime
