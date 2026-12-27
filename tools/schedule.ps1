# Preview by default. Only -Install creates a per-user Windows task.
[CmdletBinding(SupportsShouldProcess)]
param(
    [ValidatePattern('^(?:[01][0-9]|2[0-3]):[0-5][0-9]$')]
    [string]$At = '08:00',
    [ValidateRange(0, 5000)]
    [int]$MaxRequests = 4,
    [switch]$Install
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = (Get-Command python.exe -CommandType Application -ErrorAction Stop).Source
}
$name = 'BriefMe - Daily edition'
$arguments = '-B run.py --lite --max-requests ' + $MaxRequests + ' --no-open'
Write-Output "Daily at $At local time while logged in"
Write-Output "In $root"
Write-Output "$python $arguments"
if (-not $Install) {
    Write-Output 'Preview only. Pass -Install to register the task.'
    return
}
if ($PSCmdlet.ShouldProcess($name, 'Register a daily reading update')) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        throw 'A BriefMe task already exists. Edit it in Windows Task Scheduler.'
    }
    $action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -Daily -At $At
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 1)
    $principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal
}
