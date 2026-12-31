# Manage Windows Scheduled Tasks and VBS shims for the isolated reader architecture.
#
# Phases:
#   -Phase status   : inspect current tasks, VBS shims, and reader_pub manifest (read-only)
#   -Phase prepare  : install PublishReader (disabled), BriefingWorker (stopped), PillScorer,
#                     and switch EmbedNewArticles to --embed-only. Does NOT flip Dashboard/Prewarm.
#   -Phase cutover  : verify data\reader_pub\current.json is valid, enable PublishReader,
#                     start BriefingWorker (:8017), point Prewarm to :8017, and update
#                     GDELT-Dashboard action to --public-reader --reader-root.
#                     Caller must restart GDELT-Dashboard separately under deploy_guard.ps1.
#   -Phase rollback : revert Dashboard, Prewarm, and EmbedNewArticles to legacy actions and
#                     stop/disable BriefingWorker, PublishReader, and PillScorer.
#                     Never touches dev (:8016) or deletes data\reader_pub.
#
# Usage:
#   powershell -File scripts\register_isolated_reader_tasks.ps1 -Phase status
#   powershell -File scripts\register_isolated_reader_tasks.ps1 -Phase prepare [-DryRun]
#   powershell -File scripts\register_isolated_reader_tasks.ps1 -Phase cutover [-DryRun]
#   powershell -File scripts\register_isolated_reader_tasks.ps1 -Phase rollback [-DryRun]

param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("status", "prepare", "cutover", "rollback")]
    [string]$Phase,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

$repo       = "$env:USERPROFILE\Code_Library\gdelt-events"
$py         = "$repo\.venv\Scripts\python.exe"
$binDir     = "$env:USERPROFILE\bin"
$logDir     = "$repo\data\logs"
$readerRoot = "$repo\data\reader_pub"
$sourceDb   = "$repo\data\gdelt.duckdb"
$workerPort = 8017

$vbsPublish = "$binDir\gdelt_publish_reader_hidden.vbs"
$vbsScorer  = "$binDir\gdelt_pill_scorer_hidden.vbs"
$vbsEmbed   = "$binDir\gdelt_embed_new_articles_hidden.vbs"
$vbsPrewarm = "$binDir\gdelt_prewarm_hidden.vbs"

$currentUser = (whoami).Trim()
$s4uPrincipal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType S4U -RunLevel Limited

function Show-State {
    Write-Output "=== Isolated Reader Task Status ==="
    foreach ($name in @("GDELT-Dashboard", "GDELT-BriefingWorker", "GDELT-PublishReader",
                        "GDELT-BriefingPrewarm", "GDELT-EmbedNewArticles", "GDELT-PillScorer")) {
        $t = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        if ($t) {
            $a = $t.Actions[0]
            Write-Output ("  {0,-24} state={1,-10} exec={2} args={3}" -f $name, $t.State, $a.Execute, $a.Arguments)
        } else {
            Write-Output ("  {0,-24} ABSENT" -f $name)
        }
    }
    $manifest = Join-Path $readerRoot "current.json"
    if (Test-Path $manifest) {
        Write-Output "  reader_pub manifest: PRESENT ($manifest)"
    } else {
        Write-Output "  reader_pub manifest: ABSENT ($manifest)"
    }
    $w = Get-NetTCPConnection -LocalPort $workerPort -State Listen -ErrorAction SilentlyContinue
    if ($w) {
        Write-Output "  worker :$workerPort listener: pid=$($w.OwningProcess)"
    } else {
        Write-Output "  worker :$workerPort listener: none"
    }
}

function Write-Vbs([string]$Path, [string]$Content) {
    if ($DryRun) {
        Write-Output "[DryRun] would write $Path"
        return
    }
    New-Item -ItemType Directory -Force -Path (Split-Path $Path -Parent) | Out-Null
    $bak = "$Path.pre_isolated.bak"
    if ((Test-Path $Path) -and -not (Test-Path $bak)) {
        Copy-Item $Path $bak -Force
    }
    Set-Content -Path $Path -Value $Content -Encoding ASCII
}

$publishVbsContent = @"
' Runs GDELT reader_publication hidden (steady-state 2-day dirty refresh).
Q = Chr(34)
py = "$py"
script = "$repo\pipeline\reader_publication.py"
src = "$sourceDb"
pub = "$readerRoot"
logPath = "$logDir\reader_publish.log"
cmd = "cmd /c " & Q & " " & Q & py & Q & " -u " & Q & script & Q & " --source " & Q & src & Q & " --root " & Q & pub & Q & " --recent-dirty-days 2 --keep-generations 2 --max-age-minutes 120 --retry-busy-seconds 180 >> " & Q & logPath & Q & " 2>&1 " & Q
exitCode = CreateObject("WScript.Shell").Run(cmd, 0, True)
WScript.Quit exitCode
"@

$scorerVbsContent = @"
' Runs GDELT pill scorer independently of article embedding.
Q = Chr(34)
py = "$py"
script = "$repo\pipeline\embed_new_articles.py"
logPath = "$logDir\pill_scorer.log"
cmd = "cmd /c " & Q & " " & Q & py & Q & " -u " & Q & script & Q & " --score-only >> " & Q & logPath & Q & " 2>&1 " & Q
exitCode = CreateObject("WScript.Shell").Run(cmd, 0, True)
WScript.Quit exitCode
"@

$embedOnlyVbsContent = @"
' Runs GDELT embed_new_articles hidden (--embed-only; scoring runs in GDELT-PillScorer).
Q = Chr(34)
py = "$py"
script = "$repo\pipeline\embed_new_articles.py"
logPath = "$logDir\embed_new.log"
cmd = "cmd /c " & Q & " " & Q & py & Q & " -u " & Q & script & Q & " --embed-only >> " & Q & logPath & Q & " 2>&1 " & Q
exitCode = CreateObject("WScript.Shell").Run(cmd, 0, True)
WScript.Quit exitCode
"@

$embedLegacyVbsContent = @"
' Runs GDELT embed_new_articles hidden. stdout/stderr appended to data/logs/embed_new.log.
Q = Chr(34)
py = "$py"
script = "$repo\pipeline\embed_new_articles.py"
logPath = "$logDir\embed_new.log"
cmd = "cmd /c " & Q & " " & Q & py & Q & " -u " & Q & script & Q & " >> " & Q & logPath & Q & " 2>&1 " & Q
exitCode = CreateObject("WScript.Shell").Run(cmd, 0, True)
WScript.Quit exitCode
"@

$prewarmSplitVbsContent = @"
' Runs GDELT briefing pre-warm hidden (generation POSTs routed to :$workerPort).
Q = Chr(34)
py = "$py"
script = "$repo\pipeline\prewarm_briefings.py"
logPath = "$logDir\prewarm.log"
cmd = "cmd /c " & Q & " " & Q & py & Q & " -u " & Q & script & Q & " --generation-port $workerPort >> " & Q & logPath & Q & " 2>&1 " & Q
CreateObject("WScript.Shell").Run cmd, 0, False
"@

$prewarmLegacyVbsContent = @"
' Runs GDELT briefing pre-warm hidden. stdout/stderr appended to data/logs/prewarm.log.
Q = Chr(34)
py = "$py"
script = "$repo\pipeline\prewarm_briefings.py"
logPath = "$logDir\prewarm.log"
cmd = "cmd /c " & Q & " " & Q & py & Q & " -u " & Q & script & Q & " >> " & Q & logPath & Q & " 2>&1 " & Q
CreateObject("WScript.Shell").Run cmd, 0, False
"@

if ($Phase -eq "status") {
    Show-State
    exit 0
}

if ($Phase -eq "prepare") {
    Write-Vbs $vbsPublish $publishVbsContent
    Write-Vbs $vbsScorer  $scorerVbsContent
    Write-Vbs $vbsEmbed   $embedOnlyVbsContent

    if ($DryRun) {
        Write-Output "[DryRun] would register GDELT-PublishReader (disabled), GDELT-PillScorer (15m), GDELT-BriefingWorker (stopped)"
        Show-State
        exit 0
    }

    New-Item -ItemType Directory -Force -Path $logDir | Out-Null

    # 1. GDELT-PublishReader (15m at :01/:16/:31/:46, disabled until bootstrap completes)
    $pubAction  = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbsPublish`""
    $pubTrigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).Date.AddMinutes(1)) `
        -RepetitionInterval (New-TimeSpan -Minutes 15) `
        -RepetitionDuration (New-TimeSpan -Days 3650)
    $pubSet = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
    Unregister-ScheduledTask -TaskName "GDELT-PublishReader" -Confirm:$false -ErrorAction SilentlyContinue
    Register-ScheduledTask -TaskName "GDELT-PublishReader" -Action $pubAction -Trigger $pubTrigger `
        -Settings $pubSet -Principal $s4uPrincipal `
        -Description "15-min incremental DuckDB/Parquet publication for isolated dashboard reads" | Out-Null
    Disable-ScheduledTask -TaskName "GDELT-PublishReader" | Out-Null

    # 2. GDELT-PillScorer (15m at :05/:20/:35/:50, independent of embedding)
    $scAction  = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbsScorer`""
    $scTrigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).Date.AddMinutes(5)) `
        -RepetitionInterval (New-TimeSpan -Minutes 15) `
        -RepetitionDuration (New-TimeSpan -Days 3650)
    $scSet = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 60)
    Unregister-ScheduledTask -TaskName "GDELT-PillScorer" -Confirm:$false -ErrorAction SilentlyContinue
    Register-ScheduledTask -TaskName "GDELT-PillScorer" -Action $scAction -Trigger $scTrigger `
        -Settings $scSet -Principal $s4uPrincipal `
        -Description "15-min AI pill scoring decoupled from article embedding" | Out-Null

    # 3. GDELT-BriefingWorker (loopback :8017, registered now, started in cutover)
    $wAction = New-ScheduledTaskAction -Execute $py `
        -Argument "`"$repo\dashboard\serve.py`" --briefing-worker --port $workerPort --reader-root `"$readerRoot`"" `
        -WorkingDirectory "$repo\dashboard"
    $wTrig1 = New-ScheduledTaskTrigger -AtStartup
    $wTrig2 = New-ScheduledTaskTrigger -AtLogOn
    $wSet = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
    Unregister-ScheduledTask -TaskName "GDELT-BriefingWorker" -Confirm:$false -ErrorAction SilentlyContinue
    Register-ScheduledTask -TaskName "GDELT-BriefingWorker" -Action $wAction -Trigger @($wTrig1, $wTrig2) `
        -Settings $wSet -Principal $s4uPrincipal `
        -Description "Loopback-only GDELT briefing/radar generation worker on :$workerPort" | Out-Null
    Disable-ScheduledTask -TaskName "GDELT-BriefingWorker" | Out-Null

    Show-State
    exit 0
}

if ($Phase -eq "cutover") {
    # Hard safety gate: validate the live reader_pub catalog before flipping Dashboard.
    $manifest = Join-Path $readerRoot "current.json"
    if (-not (Test-Path $manifest)) {
        throw "Cutover refused: $manifest does not exist. Run the one-time bootstrap publish first."
    }
    & $py -c "import sys; sys.path.insert(0, r'$repo'); from pathlib import Path; from pipeline import reader_publication as rp; m = rp.current(Path(r'$readerRoot')); print('VALID_PUBLICATION', m['generation'], m['parts']['gal']['latest'])"
    if ($LASTEXITCODE -ne 0) {
        throw "Cutover refused: reader_pub validation failed."
    }

    if ($DryRun) {
        Write-Output "[DryRun] would enable PublishReader & BriefingWorker, point Prewarm to :$workerPort, and switch GDELT-Dashboard action to --public-reader --reader-root"
        exit 0
    }

    Enable-ScheduledTask -TaskName "GDELT-PublishReader" | Out-Null
    Enable-ScheduledTask -TaskName "GDELT-BriefingWorker" | Out-Null
    Start-ScheduledTask  -TaskName "GDELT-BriefingWorker"

    # Wait for loopback :8017 worker to answer 404 on GET /api/warmstate (worker role proof)
    $deadline = (Get-Date).AddSeconds(60)
    $workerOk = $false
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 2
        try {
            $null = Invoke-WebRequest -Uri "http://127.0.0.1:$workerPort/api/warmstate" -UseBasicParsing -TimeoutSec 3
        } catch [System.Net.WebException] {
            $resp = $_.Exception.Response
            if ($resp -and [int]$resp.StatusCode -eq 404) {
                $workerOk = $true
                break
            }
        } catch { }
    }
    if (-not $workerOk) {
        throw "Cutover halted: GDELT-BriefingWorker did not answer 404 on 127.0.0.1:$workerPort within 60s."
    }
    Write-Output "Briefing worker verified healthy on 127.0.0.1:$workerPort"

    Write-Vbs $vbsPrewarm $prewarmSplitVbsContent

    $dashAction = New-ScheduledTaskAction -Execute $py `
        -Argument "`"$repo\dashboard\serve.py`" --public-reader --reader-root `"$readerRoot`"" `
        -WorkingDirectory "$repo\dashboard"
    Set-ScheduledTask -TaskName "GDELT-Dashboard" -Action $dashAction | Out-Null
    Write-Output "Updated GDELT-Dashboard action. Restart production via guarded scripts\restart_dash.ps1 now."
    Show-State
    exit 0
}

if ($Phase -eq "rollback") {
    if ($DryRun) {
        Write-Output "[DryRun] would revert GDELT-Dashboard, Prewarm, EmbedNewArticles and stop/disable PublishReader, BriefingWorker, PillScorer"
        exit 0
    }

    $legacyDash = New-ScheduledTaskAction -Execute $py `
        -Argument "`"$repo\dashboard\serve.py`"" `
        -WorkingDirectory "$repo\dashboard"
    Set-ScheduledTask -TaskName "GDELT-Dashboard" -Action $legacyDash | Out-Null

    Write-Vbs $vbsPrewarm $prewarmLegacyVbsContent
    Write-Vbs $vbsEmbed   $embedLegacyVbsContent

    foreach ($name in @("GDELT-PublishReader", "GDELT-BriefingWorker", "GDELT-PillScorer")) {
        $t = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        if ($t) {
            Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
            Disable-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue | Out-Null
        }
    }

    # Clear ONLY loopback :8017 if the worker child lingered
    $w = Get-NetTCPConnection -LocalPort $workerPort -State Listen -ErrorAction SilentlyContinue
    if ($w) {
        Stop-Process -Id $w.OwningProcess -Force -ErrorAction SilentlyContinue
    }

    Write-Output "Rolled back scheduled tasks and shims. Restart production via guarded scripts\restart_dash.ps1."
    Show-State
    exit 0
}
