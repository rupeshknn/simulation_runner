# Registers the on-demand 'SimulationRunner' task: Run-Simulation.ps1 in the current user's interactive desktop session (so it
# has the session's SMB credentials). The user must stay logged in to the desktop (disconnecting RDP is fine, signing
# out is not). Run on the sim PC as that user, from the runner's folder; re-running replaces the task. No passwords stored.
#   first host:  powershell -File register_task.ps1                 (the queue folder of config.json)
#   others:      powershell -File register_task.ps1 -Queue sim3     (its subfolder sim3\)
# One runner per machine: jobs submitted as parallel run beside the queued ones (Run-Simulation.ps1).
# The UNC path is built here, not passed in: ssh/cmd quoting drops a backslash from a leading \\.
param([string]$Queue = '')
$dir = $PSScriptRoot
$cfg = Get-Content -Raw -LiteralPath (Join-Path $dir 'config.json') | ConvertFrom-Json
$base = '{0}\{1}' -f $cfg.share, $cfg.queue
$arg = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}\Run-Simulation.ps1"' -f $dir
if ($Queue) { $arg += ' -QueueRoot "{0}"' -f (Join-Path $base $Queue) }
$name = 'SimulationRunner'
$action = New-ScheduledTaskAction `
    -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" `
    -Argument $arg `
    -WorkingDirectory $dir
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
# no time limit (2026-11-08): the runner lives as long as its queue has work; a long scheduler worker would otherwise be
# cut off when the runner reaches the limit (was 7 days)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Seconds 0)
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
}
Register-ScheduledTask -TaskName $name -Action $action -Principal $principal -Settings $settings | Out-Null
Get-ScheduledTask -TaskName $name | Select-Object TaskName, State
