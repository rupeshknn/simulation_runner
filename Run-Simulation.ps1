<#
SimulationRunner: runs submitted simulation jobs on a sim PC inside the logged-in user's desktop session. It is started on demand
by the 'SimulationRunner' scheduled task (register_task.ps1), so it has the session's SMB credentials and mapped drives.
Install: a local folder on the sim PC with this file, register_task.ps1 and config.json (share, drive, queue).

Queue on the share ($QueueRoot):  pending\<id>.json  ->  running\  ->  done\ or failed\
  manifest  { "id": "...", "kind": "tth" | "bat", "mode": "queue" | "parallel", "rank": <real>, "workdir": "<UNC folder>",
              "input": "settings_ix.json"          (kind tth: runs  tth -i <input>  in workdir)
              "bat": "run_shadow.bat", "args": []  (kind bat: runs  cmd /c <workdir>\<bat> <args>),
              "submitted": "...", "note": "..." }
  status\<id>.json   { id, kind, mode, workdir, state: running | done | failed, host, start, end, exit_code, error,
                       stdout }
  logs\<id>.stdout.txt (stdout and stderr)
The share refuses a rename now and then (2026-12-23: that ended two runners). So the status files are
written in place, and a manifest move is tried 3 times, 5 s apart; if it still fails the runner logs it and goes on with
the other jobs: a job that could not be claimed stays in pending\ until the next runner start, the manifest of a job that
has ended stays in running\ (its status file is right; move it by hand).
Modes: "queue" jobs (the default) run one at a time in order of "rank" (lowest first; a real number, so a job can
always go between two others; no rank = last), ties by modification time, then name; "parallel" jobs start as soon as
the runner sees them, beside whatever else runs. The runner checks pending\ every few seconds, so jobs submitted while it works
are picked up without another start, and it exits when nothing is pending or running. One runner per queue (lock
file; the task also has MultipleInstances IgnoreNew). Each job runs in its own visible console window titled
"(<owner>) SIM JOB <id>" (owner: config.json). A job may set its own title; "(<owner>)" is put back in front of it
within a second, so everyone at the PC sees whose job it is. The job runs from jobs\<id>.cmd (cd /d to the workdir on the session's drive when it maps the share, so no
drive letter is mapped per job, 2026-11-12; otherwise pushd to the workdir, the job, popd: the temporary letter is
released, 2026-11-02, but not when the job is killed). Submitters write pending\<id>.tmp and rename it to <id>.json, so a half-written manifest is never
picked up. Stdin comes from an empty file, so a 'pause' in a bat cannot hang a job.
Runner events: runner.log next to this file.
Back-channel to the laptop (2026-11-02): each job gets SIM_EVENTS = <queue>\events.log and SIM_JOB_ID = its id in its
environment, so a bat can post its own progress or errors, e.g.
    if defined SIM_EVENTS >>"%SIM_EVENTS%" echo %date% %time:~0,8% %SIM_JOB_ID% tth done
The runner adds its own errors there too. The laptop's 'sim_queue.py events --follow' streams these lines with the
job starts / finishes / failures it reads from status\.
#>
param([string]$QueueRoot = '',  # default: the queue folder of config.json
      [string]$Window = 'Normal',
      [int]$PollSeconds = 10)
$ErrorActionPreference = 'Stop'
$Here = $PSScriptRoot
$RunnerLog = Join-Path $Here 'runner.log'
$NoInput = Join-Path $Here 'no_input.txt'
$Cfg = Get-Content -Raw -LiteralPath (Join-Path $Here 'config.json') | ConvertFrom-Json
if (-not $QueueRoot) { $QueueRoot = '{0}\{1}' -f $Cfg.share, $Cfg.queue }
$ShareRe = '^(' + ((@($Cfg.share) + @($Cfg.share_aliases) | Where-Object { $_ } | ForEach-Object { [regex]::Escape($_) }) -join '|') + ')(?=\\|$)'

$Owner = if ($Cfg.owner) { '({0}) ' -f $Cfg.owner } else { '' }  # in front of every window title
try { $Host.UI.RawUI.WindowTitle = $Owner + 'SimulationRunner' } catch { }  # no console: nothing to name

function Log([string]$m) {
    Add-Content -LiteralPath $RunnerLog -Value ('{0}  {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m)
}

function Post-Event([string]$m) {
    # one line in <queue>\events.log for the laptop (sim_queue.py events); never fatal
    try {
        Add-Content -LiteralPath (Join-Path $QueueRoot 'events.log') -Encoding UTF8 `
                    -Value ('{0} {1} {2}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $env:COMPUTERNAME, $m)
    } catch { Log "could not post event: $($_.Exception.Message)" }
}

function Invoke-Retry([string]$what, [scriptblock]$do) {
    # a step on the share: at most 3 attempts, 5 s apart. Never throws, so the other jobs go on; $false = it did not work
    foreach ($attempt in 1..3) {
        try { $null = & $do; return $true } catch { $why = $_.Exception.Message }
        if ($attempt -lt 3) { Start-Sleep -Seconds 5 }
    }
    Log "gave up after 3 attempts: $what ($why)"
    Post-Event "gave up after 3 attempts: $what ($why)"
    return $false
}

function Write-InPlace([string]$path, [string]$text) {
    # overwrites the file itself (no temporary file, no rename); readers may have it open
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($text)
    $fs = [System.IO.File]::Open($path, 'OpenOrCreate', 'Write', 'ReadWrite, Delete')
    try { $fs.Write($bytes, 0, $bytes.Length); $fs.SetLength($bytes.Length) } finally { $fs.Dispose() }
}

function Write-Status([string]$id, $obj) {
    $null = Invoke-Retry "write status\$id.json" {
        Write-InPlace (Join-Path $QueueRoot "status\$id.json") ($obj | ConvertTo-Json -Depth 5)
    }
}

function Move-Manifest([string]$from, [string]$to) {
    # $true once the manifest is at $to (an attempt can report an error although the file has moved)
    Invoke-Retry "move $from to $to" {
        if ((Test-Path -LiteralPath $from) -or -not (Test-Path -LiteralPath $to)) {
            Move-Item -LiteralPath $from -Destination $to -Force
        }
    }
}

function Start-SimJob([System.IO.FileInfo]$file, $job) {
    # claims the manifest and starts its window; returns the active-job record, or $null if it failed to start
    $id = $file.BaseName
    $running = Join-Path $QueueRoot "running\$($file.Name)"
    if (-not (Move-Manifest $file.FullName $running)) {
        $script:skipped += $file.Name
        return $null
    }
    $status = [ordered]@{ id = $id; kind = $null; mode = $null; workdir = $null; state = 'running'
                          host = $env:COMPUTERNAME; start = (Get-Date -Format o); end = $null; exit_code = $null
                          error = $null; stdout = (Join-Path $QueueRoot "logs\$id.stdout.txt") }
    $rec = @{ id = $id; file = $file.Name; running = $running; status = $status; proc = $null }
    try {
        $status.kind = $job.kind
        $status.mode = if ($job.mode) { $job.mode } else { 'queue' }
        $status.workdir = $job.workdir
        if (-not $job.workdir -or -not (Test-Path -LiteralPath $job.workdir -PathType Container)) {
            throw "workdir not found: $($job.workdir)"
        }
        switch ($job.kind) {
            'tth' {
                if (-not (Test-Path -LiteralPath (Join-Path $job.workdir $job.input))) { throw "input not found: $($job.input)" }
                $cmdline = 'tth -i "{0}"' -f $job.input
            }
            'bat' {
                $bat = Join-Path $job.workdir $job.bat
                if (-not (Test-Path -LiteralPath $bat)) { throw "bat not found: $bat" }
                $extra = if ($job.args) { ' ' + (($job.args | ForEach-Object { '"{0}"' -f $_ }) -join ' ') } else { '' }
                $cmdline = '"{0}"{1}' -f $bat, $extra
            }
            default { throw "unknown job kind '$($job.kind)'" }
        }
        # its own visible console window (like 'start'), so anyone at the PC sees a simulation is running; output goes
        # to the console, a local copy (logs\<id>.stdout.txt next to this file) and the share log, the exit code kept.
        # The share log is opened, appended and closed per line (2026-11-09: Tee-Object held one handle for the job's
        # life; an SMB reconnect invalidated it and the share log stopped for good while
        # the job ran on). Lines the share refuses wait and go with the next line; at the end the rest is retried
        # every 30 s until it lands. A write that fails half way can repeat a few lines in the share copy.
        $wrapper = Join-Path $Here "jobs\$id.ps1"
        $localLog = Join-Path $Here "logs\$id.stdout.txt"
        New-Item -ItemType Directory -Force -Path (Join-Path $Here 'jobs'), (Join-Path $Here 'logs') | Out-Null
        # cmd cannot use a UNC working directory. A workdir on the share runs from the session's own drive (config.json) when it maps
        # that share (2026-11-12: pushd maps a temporary drive letter per job, and a job that is killed never reaches
        # its popd, so killed jobs left U:, T:, ... behind; cd /d maps nothing). Otherwise pushd as before (a
        # temporary letter, released by the popd). The job runs from its own .cmd file: into the workdir, the job
        # (call: control comes back), its exit code kept, popd if pushd was used, that exit code.
        $cmdFile = Join-Path $Here "jobs\$id.cmd"
        $zRoot = try { (Get-PSDrive -Name $Cfg.drive.TrimEnd(':') -PSProvider FileSystem -ErrorAction Stop).DisplayRoot } catch { $null }
        $onZ = $null
        if ($zRoot -and $zRoot.TrimEnd('\') -match ($ShareRe + '$') -and $job.workdir -match $ShareRe) {
            $onZ = $Cfg.drive + ($job.workdir -replace $ShareRe, '')
            if ($onZ -eq $Cfg.drive) { $onZ += '\' }
            if (-not (Test-Path -LiteralPath $onZ -PathType Container)) { $onZ = $null }
        }
        $enter = if ($onZ) { 'cd /d "{0}" || exit /b 9009' -f $onZ } else { 'pushd "{0}" || exit /b 9009' -f $job.workdir }
        @(
            '@echo off'
            $enter
            ('call {0} < "{1}"' -f $cmdline, $NoInput)
            'set "SIM_RC=%errorlevel%"'
            $(if (-not $onZ) { 'popd' })
            'exit /b %SIM_RC%'
        ) | Where-Object { $_ } | Set-Content -LiteralPath $cmdFile -Encoding ASCII
        $q = { param($s) "'" + ($s -replace "'", "''") + "'" }
        @"
`$owner = $(& $q $Owner)
[Console]::Title = `$owner + 'SIM JOB $id'
if (`$owner) {  # a job can change the title (cmd 'title'): keep the owner in front of whatever it sets
    `$keeper = [powershell]::Create().AddScript({
        param(`$owner)
        while (`$true) {
            try { `$t = [Console]::Title; if (-not `$t.Contains(`$owner.Trim())) { [Console]::Title = `$owner + `$t } } catch { }
            Start-Sleep -Milliseconds 500
        }
    }).AddArgument(`$owner)
    [void]`$keeper.BeginInvoke()
}
Set-Location -LiteralPath $(& $q $Here)
`$env:SIM_EVENTS = $(& $q (Join-Path $QueueRoot 'events.log'))
`$env:SIM_JOB_ID = $(& $q $id)
`$shareLog = $(& $q $status.stdout)
`$enc = New-Object System.Text.UnicodeEncoding(`$false, `$true)  # UTF-16LE with a BOM, as Tee-Object wrote
`$local = New-Object System.IO.StreamWriter($(& $q $localLog), `$true, `$enc)
`$local.AutoFlush = `$true
`$pending = New-Object System.Text.StringBuilder
`$shareOk = `$true
function Note([string]`$s) {  # a runner note: console, local copy, share copy (with the next push)
    [Console]::Out.WriteLine(`$s); `$local.WriteLine(`$s); [void]`$pending.AppendLine(`$s)
}
function Push-Share {
    if (`$pending.Length -eq 0) { return `$true }
    try {
        `$fs = [System.IO.File]::Open(`$shareLog, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write,
                                     [System.IO.FileShare]::ReadWrite)
        try {
            if (`$fs.Position -eq 0) { `$b = `$enc.GetPreamble(); `$fs.Write(`$b, 0, `$b.Length) }
            `$b = `$enc.GetBytes(`$pending.ToString()); `$fs.Write(`$b, 0, `$b.Length)
        } finally { `$fs.Dispose() }
        [void]`$pending.Clear()
        if (-not `$script:shareOk) { `$script:shareOk = `$true; Note "[runner `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] share log writable again" }
        return `$true
    } catch {
        if (`$script:shareOk) {
            `$script:shareOk = `$false
            Note "[runner `$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] share log write failed (`$(`$_.Exception.Message)); lines buffered, retried with each new line"
        }
        return `$false
    }
}
& `$env:ComSpec /c ('"' + $(& $q $cmdFile) + '" 2>&1') | ForEach-Object {
    `$line = [string]`$_
    [Console]::Out.WriteLine(`$line); `$local.WriteLine(`$line); [void]`$pending.AppendLine(`$line)
    [void](Push-Share)
}
`$rc = `$LASTEXITCODE
while (-not (Push-Share)) { Start-Sleep -Seconds 30 }
`$local.Dispose()
exit `$rc
"@ | Set-Content -LiteralPath $wrapper -Encoding UTF8
        Write-Status $id $status
        $rec.proc = Start-Process -FilePath "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" `
                                  -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"{0}"' -f $wrapper)) `
                                  -WorkingDirectory $Here -WindowStyle $Window -PassThru
        $null = $rec.proc.Handle  # keep a handle so ExitCode is readable after the process ends
        Log "job $id ($($job.kind), $($status.mode)) started in $($job.workdir)"
        return $rec
    } catch {
        $status.state = 'failed'
        $status.error = $_.Exception.Message
        Finish-SimJob $rec
        return $null
    }
}

function Finish-SimJob($rec) {
    $s = $rec.status
    if ($rec.proc) {
        $s.exit_code = $rec.proc.ExitCode
        $s.state = if ($rec.proc.ExitCode -eq 0) { 'done' } else { 'failed' }
    }
    $s.end = Get-Date -Format o
    Write-Status $rec.id $s
    $null = Move-Manifest $rec.running (Join-Path $QueueRoot "$($s.state)\$($rec.file)")
    Log "job $($rec.id) $($s.state) (exit code $($s.exit_code)) $($s.error)"
}

try {
    $lock = [System.IO.File]::Open((Join-Path $Here 'runner.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
} catch {
    Log 'another runner holds the lock (it picks up new jobs itself); exiting'
    exit 0
}

try {
    if (-not (Test-Path -LiteralPath $NoInput)) { Set-Content -LiteralPath $NoInput -Value "`r`n`r`n`r`n" }
    foreach ($d in 'pending', 'running', 'done', 'failed', 'status', 'logs') {
        New-Item -ItemType Directory -Force -Path (Join-Path $QueueRoot $d) | Out-Null
    }
    Log "runner started (pid $PID, user $env:USERDOMAIN\$env:USERNAME, queue $QueueRoot)"
    $active = @()        # records of running jobs
    $skipped = @()       # manifests that could not be claimed: left in pending\ for the next runner start
    $down = $false
    while ($true) { try {
        $ended = @($active | Where-Object { $_.proc.HasExited })
        $active = @($active | Where-Object { $ended -notcontains $_ })
        foreach ($r in $ended) { Finish-SimJob $r }
        # queued jobs in order of the manifest's rank (a real number, lowest first; none = last), then modification
        # time, then name; a manifest that can't be read now (being rewritten) waits for the next poll
        $pending = @(Get-ChildItem -LiteralPath (Join-Path $QueueRoot 'pending') -File |
                     Where-Object { $_.Extension -eq '.json' -and $skipped -notcontains $_.Name } | ForEach-Object {
                         $j = try { Get-Content -Raw -LiteralPath $_.FullName | ConvertFrom-Json } catch { $null }
                         if ($j) {
                             $rank = if ($null -ne $j.rank) { [double]$j.rank } else { [double]::PositiveInfinity }
                             [pscustomobject]@{ file = $_; job = $j; mode = $j.mode; rank = $rank }
                         }
                     } | Sort-Object rank, { $_.file.LastWriteTime }, { $_.file.Name })
        foreach ($p in $pending) {
            $f, $mode = $p.file, $p.mode
            if ($mode -eq 'parallel') {
                $r = Start-SimJob $f $p.job; if ($r) { $active += $r }
            } elseif (-not ($active | Where-Object { $_.status.mode -ne 'parallel' })) {
                $r = Start-SimJob $f $p.job; if ($r) { $active += $r }   # the next queued job, once no queued job runs
            }
        }
        $left = @(Get-ChildItem -LiteralPath (Join-Path $QueueRoot 'pending') -File |
                  Where-Object { $_.Extension -eq '.json' -and $skipped -notcontains $_.Name })
        if ($down) { $down = $false; Log 'queue reachable again' }
        if (-not $active -and -not $left) { break }
        } catch {  # e.g. the share is away: running jobs are not touched, the queue is read again at the next poll
            if (-not $down) { $down = $true; Log "queue check failed, trying again every $PollSeconds s: $($_.Exception.Message)" }
        }
        Start-Sleep -Seconds $PollSeconds
    }
    Log 'nothing pending or running; runner exiting'
} catch {
    Log "runner error: $($_.Exception.Message)"
    Post-Event "runner error: $($_.Exception.Message)"
} finally {
    $lock.Close()
}
