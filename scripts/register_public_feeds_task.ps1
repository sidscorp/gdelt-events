# Registers GDELT-PublicFeeds: isolated 2-hour refresh of free official feeds
# (CISA KEV, Federal Register, WHO DON, GitHub Advisories, CDC HAN) into
# data/public_feeds.db. Zero DuckDB writes, zero LLM calls.

$name = 'GDELT-PublicFeeds'
$py   = "$env:USERPROFILE\Code_Library\gdelt-events\.venv\Scripts\python.exe"
$repo = "$env:USERPROFILE\Code_Library\gdelt-events"
$vbs  = "$env:USERPROFILE\bin\gdelt_public_feeds_hidden.vbs"

# VBS shim so the task never flashes a console window; absolute script path
# because scheduled tasks inherit C:\Windows\System32 as cwd.
@"
Q = Chr(34)
py = "$py"
script = "$repo\pipeline\public_feeds_ingest.py"
logf = "$repo\data\logs\public_feeds_task.log"
cmd = "cmd /c " & Q & " " & Q & py & Q & " -u " & Q & script & Q & " --source all --days-back 7 >> " & Q & logf & Q & " 2>&1 " & Q
CreateObject("WScript.Shell").Run cmd, 0, False
"@ | Set-Content -Path $vbs -Encoding ASCII

Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue

$action  = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "`"$vbs`""
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddHours(1) `
    -RepetitionInterval (New-TimeSpan -Hours 2) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$set     = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger `
    -Settings $set -Description '2-hour refresh of official public feeds into data/public_feeds.db' | Out-Null

$t = Get-ScheduledTask -TaskName $name
Write-Output "registered: $name  state=$($t.State)"
Write-Output "next run  : $((Get-ScheduledTaskInfo -TaskName $name).NextRunTime)"
