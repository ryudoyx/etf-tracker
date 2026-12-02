# Install the integrated IM jobs without depending on the legacy project.
$ErrorActionPreference = 'Stop'
$projectRoot = $PSScriptRoot
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Install project dependencies first.' }
$jobSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 3)
$entryTrigger = New-ScheduledTaskTrigger -Daily -At '14:25'
$entryTrigger.Repetition = New-CimInstance -CimClass (Get-CimClass -Namespace 'Root/Microsoft/Windows/TaskScheduler' -ClassName 'MSFT_TaskRepetitionPattern') -ClientOnly -Property @{Interval='PT5M';Duration='PT35M';StopAtDurationEnd=$false}
$exitTrigger = New-ScheduledTaskTrigger -Daily -At '09:32'
$exitTrigger.Repetition = New-CimInstance -CimClass (Get-CimClass -Namespace 'Root/Microsoft/Windows/TaskScheduler' -ClassName 'MSFT_TaskRepetitionPattern') -ClientOnly -Property @{Interval='PT5M';Duration='PT15M';StopAtDurationEnd=$false}
$archiveTrigger = New-ScheduledTaskTrigger -Daily -At '15:31'
$jobs = @(
    @{ Name='ETF_IM_entry'; Mode='entry'; Trigger=$entryTrigger },
    @{ Name='ETF_IM_exit'; Mode='exit'; Trigger=$exitTrigger },
    @{ Name='ETF_IM_archive'; Mode='archive'; Trigger=$archiveTrigger }
)
foreach ($job in $jobs) {
    $jobAction = New-ScheduledTaskAction -Execute $pythonPath -Argument ('-X utf8 -m etf_tracker im ' + $job.Mode) -WorkingDirectory $projectRoot
    Register-ScheduledTask -TaskName $job.Name -Action $jobAction -Trigger $job.Trigger -Settings $jobSettings -Description ('ETF Track integrated IM strategy: ' + $job.Mode + '; signals and manual fill records only.') -Force | Out-Null
}
# Disable the old schedules only after every new job has been registered.
foreach ($legacyName in @('opencode_fangliang_entry','opencode_fangliang_exit')) {
    $legacyTask = Get-ScheduledTask -TaskName $legacyName -ErrorAction SilentlyContinue
    if ($legacyTask) { Disable-ScheduledTask -InputObject $legacyTask | Out-Null }
}
Get-ScheduledTask -TaskName 'ETF_IM_*','opencode_fangliang*' | Select-Object TaskName,State
