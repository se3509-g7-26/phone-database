param([switch]$ExportDefinitions)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType S4U -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 12)
foreach ($job in @(
    @{ Name = 'DSE-M5-Pipeline'; Time = '02:10'; Argument = 'pipeline'; Export = 'task_scheduler.xml' },
    @{ Name = 'DSE-M5-Monitor'; Time = '11:10'; Argument = 'monitor'; Export = 'monitor_task_scheduler.xml' }
)) {
    $action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\cmd.exe" -Argument ('/d /c ops\run_m5.cmd ' + $job.Argument) -WorkingDirectory $repo
    $trigger = New-ScheduledTaskTrigger -Daily -At $job.Time
    $definition = @{TaskName=$job.Name; Action=$action; Trigger=$trigger; Principal=$principal; Settings=$settings}
    Register-ScheduledTask @definition -Force | Out-Null
    if ($ExportDefinitions) {
        (Export-ScheduledTask -TaskName $job.Name).Replace('encoding="UTF-16"', 'encoding="UTF-8"') |
            Set-Content -LiteralPath (Join-Path $PSScriptRoot $job.Export) -Encoding utf8
    }
    Get-ScheduledTaskInfo -TaskName $job.Name | Select-Object TaskName, NextRunTime
}
