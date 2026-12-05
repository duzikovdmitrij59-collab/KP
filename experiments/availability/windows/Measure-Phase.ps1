param([string]$CodePath = '', [ValidateSet('without_pattern','protected')][string]$Condition, [string]$RunId, [string]$OutputZip, [string]$ConnectionPath = '', [switch]$Standalone)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Client-Api.ps1')
. (Join-Path $PSScriptRoot 'Owned-Editor.ps1')

function Write-JsonFile($Path, $Value) {
    $json = ConvertTo-Json -InputObject $Value -Depth 20
    $encoding = New-Object -TypeName System.Text.UTF8Encoding -ArgumentList @($false)
    $temporary = $Path + '.tmp'
    [System.IO.File]::WriteAllText($temporary, $json, $encoding)
    Move-Item -LiteralPath $temporary -Destination $Path -Force
}
function Read-JsonFile($Path) {
    return (Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json)
}
function Get-EvidenceHash([string]$Path) {
    $stream = [System.IO.File]::OpenRead($Path)
    $hash = [System.Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($hash.ComputeHash($stream))).Replace('-','').ToLowerInvariant() }
    finally { $stream.Dispose(); $hash.Dispose() }
}
function Percentile95($Values) {
    $sorted = @($Values | Sort-Object)
    if ($sorted.Count -eq 0) { return $null }
    return [math]::Round([double]$sorted[[math]::Ceiling(0.95 * $sorted.Count) - 1], 3)
}

try {
    $connection = $null
    if (-not $Standalone) { $connection = Read-PairConnection $ConnectionPath }
    $candidates = @()
    if ($CodePath) { $candidates += $CodePath }
    if ($env:LOCALAPPDATA) { $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\Microsoft VS Code\Code.exe') }
    if ($env:ProgramFiles) { $candidates += (Join-Path $env:ProgramFiles 'Microsoft VS Code\Code.exe') }
    if (${env:ProgramFiles(x86)}) {
        $candidates += (Join-Path ${env:ProgramFiles(x86)} 'Microsoft VS Code\Code.exe')
    }
    $command = Get-Command code -ErrorAction SilentlyContinue
    if ($command -and $command.Source) {
        $candidates += (Join-Path (Split-Path (Split-Path $command.Source -Parent) -Parent) 'Code.exe')
    }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            $CodePath = (Resolve-Path -LiteralPath $candidate).Path
            break
        }
    }
    if (-not $CodePath -or -not (Test-Path -LiteralPath $CodePath -PathType Leaf)) {
        throw 'Code.exe was not found. Run Measure-Phase.ps1 -CodePath "C:\path\to\Code.exe".'
    }
    if ($env:VSCODE_PORTABLE -or (Test-Path -LiteralPath (Join-Path (Split-Path $CodePath -Parent) 'data'))) {
        throw 'Portable mode overrides profile isolation. Use a standard installed VS Code for this probe.'
    }

    $count = 12
    $period = 5000
    $deadline = 2000
    if ($RunId -notmatch '^[a-z0-9_]{8,100}$') { throw 'Invalid phase identity' }
    $runId = $RunId
    $runs = Join-Path $env:LOCALAPPDATA 'Coursework\VSCodeAvailability\runs'
    $base = Join-Path $runs $runId
    $workspace = Join-Path $base 'workspace'
    $probeProfileDir = Join-Path $base 'profile'
    $extensions = Join-Path $base 'empty-extensions'
    $evidence = Join-Path $workspace 'evidence'
    $export = Join-Path $base 'export'
    foreach ($directory in @($workspace, (Join-Path $probeProfileDir 'User'), $extensions, $export)) {
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
    }
    $config = [ordered]@{
        protocol = 'vscode-open-edit-save-v2'; run_id = $runId; condition = $Condition
        probes = $count; period_ms = $period; deadline_ms = $deadline
        wait_for_go = $true; measurement_scope = 'already running editor under additional VM load'
    }
    Write-JsonFile (Join-Path $workspace 'control-run.json') $config
    Write-JsonFile (Join-Path $probeProfileDir 'User\settings.json') @{
        'update.mode' = 'none'; 'extensions.autoUpdate' = $false
        'extensions.autoCheckUpdates' = $false; 'extensions.ignoreRecommendations' = $true
        'telemetry.telemetryLevel' = 'off'; 'workbench.enableExperiments' = $false
        'workbench.startupEditor' = 'none'; 'window.restoreWindows' = 'none'
        'security.workspace.trust.enabled' = $false; 'files.autoSave' = 'off'
        'files.trimFinalNewlines' = $false; 'files.trimTrailingWhitespace' = $false
        'files.insertFinalNewline' = $false; 'editor.formatOnSave' = $false
    }
    $systemInfo = [ordered]@{
        collected_at_utc = [DateTime]::UtcNow.ToString('o')
        powershell_version = $PSVersionTable.PSVersion.ToString()
        code_file_version = (Get-Item -LiteralPath $CodePath).VersionInfo.FileVersion
        code_path = $CodePath
    }
    try {
        $os = Get-CimInstance Win32_OperatingSystem
        $computer = Get-CimInstance Win32_ComputerSystem
        $drive = Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='$env:SystemDrive'"
        $systemInfo['windows_caption'] = $os.Caption
        $systemInfo['windows_version'] = $os.Version
        $systemInfo['windows_architecture'] = $os.OSArchitecture
        $systemInfo['logical_processors'] = $computer.NumberOfLogicalProcessors
        $systemInfo['ram_total_bytes'] = [double]$computer.TotalPhysicalMemory
        $systemInfo['ram_available_bytes_before'] = [double]$os.FreePhysicalMemory * 1024
        $systemInfo['system_disk_free_bytes_before'] = [double]$drive.FreeSpace
    } catch { $systemInfo['inventory_error'] = $_.Exception.Message }
    Write-JsonFile (Join-Path $export 'system.json') $systemInfo
    Write-JsonFile (Join-Path $export 'config.json') $config

    $extensionPath = Join-Path $base 'probe-extension'
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'extension') -Destination $extensionPath -Recurse
    $arguments = '--new-window --user-data-dir="' + $probeProfileDir + '" --extensions-dir="' + $extensions + '" --extensionDevelopmentPath="' + $extensionPath + '" "' + $workspace + '"'
    Write-Host 'Starting a separate VS Code measurement window.'
    Write-Host '12 probes, one every 5 seconds; deadline 2 seconds. Leave the test editor idle.'
    $launchUtc = [DateTime]::UtcNow.ToString('o')
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $env:CW_PROBE_WORKSPACE = $workspace
    Start-Process -FilePath $CodePath -ArgumentList $arguments -RedirectStandardOutput (Join-Path $base 'editor_stdout.log') -RedirectStandardError (Join-Path $base 'editor_stderr.log') | Out-Null
    $ready = $null
    $prepared = $null
    $startupMs = $null
    $goUtc = $null
    $controllerError = $null
    function Stage([string]$Name, [string]$Detail = '') {
        $entry = @{ at_utc = [DateTime]::UtcNow.ToString('o'); stage = $Name; detail = $Detail }
        $line = ConvertTo-Json -InputObject $entry -Compress
        Add-Content -LiteralPath (Join-Path $export 'controller.jsonl') -Value $line -Encoding UTF8
    }
    try {
        Stage 'editor_launched'
        Write-Host 'Preparing VS Code before additional VMs. Waiting for two successful warmups.'
        while ($watch.ElapsedMilliseconds -lt 180000) {
            if (Test-Path -LiteralPath (Join-Path $evidence 'fatal.json')) { throw 'The probe extension reported a startup error' }
            if (Test-Path -LiteralPath (Join-Path $evidence 'prepared.json')) {
                $prepared = Read-JsonFile (Join-Path $evidence 'prepared.json')
                break
            }
            Start-Sleep -Milliseconds 250
        }
        if (-not $prepared) { throw 'Probe extension preparation timed out before VM load. See editor logs.' }
        if ($prepared.run_id -ne $runId -or $prepared.condition -ne $Condition -or $prepared.warmup_operations -ne 2) { throw 'Invalid preparation identity' }
        $startupMs = $watch.ElapsedMilliseconds
        Stage 'editor_prepared'
        Write-Host 'VS Code prepared. The Mac can now create the load condition.'
        if ($connection) {
            Invoke-PairRequest $connection ('/client/prepared/' + $runId) 'Post' $prepared | Out-Null
            $waitGo = [System.Diagnostics.Stopwatch]::StartNew()
            while ($waitGo.ElapsedMilliseconds -lt 900000) {
                $phase = Invoke-PairRequest $connection '/client/phase'
                if ($phase.state -eq 'failed') { throw ('Mac stopped the experiment: ' + $phase.error) }
                if ($phase.state -eq 'ready' -and $phase.id -eq $runId) { break }
                Start-Sleep -Seconds 1
            }
            if ($phase.state -ne 'ready' -or $phase.id -ne $runId) { throw 'Timed out waiting for the prepared VM load' }
        }
        $goUtc = [DateTime]::UtcNow.ToString('o')
        Write-JsonFile (Join-Path $workspace 'go.json') @{run_id = $runId; condition = $Condition; go_at_utc = $goUtc}
        Stage 'measurement_released'
        Write-Host 'Measuring 12 operations over 60 seconds; deadline remains 2 seconds.'
        $measureWatch = [System.Diagnostics.Stopwatch]::StartNew()
        $reported = -1
        while ($measureWatch.ElapsedMilliseconds -lt ($count * $period + 30000)) {
            if (-not $ready -and (Test-Path -LiteralPath (Join-Path $evidence 'ready.json'))) { $ready = Read-JsonFile (Join-Path $evidence 'ready.json') }
            if (Test-Path -LiteralPath (Join-Path $evidence 'fatal.json')) { throw 'The probe extension reported a measurement error' }
            if (Test-Path -LiteralPath (Join-Path $evidence 'done.json')) { break }
            $observed = 0
            if (Test-Path -LiteralPath (Join-Path $evidence 'events.jsonl')) { $observed = @(Get-Content -LiteralPath (Join-Path $evidence 'events.jsonl') -Encoding UTF8).Count }
            if ($observed -ne $reported) { Write-Host ('Recorded: {0}/{1}' -f $observed,$count); $reported = $observed }
            Start-Sleep -Milliseconds 250
        }
        if (-not (Test-Path -LiteralPath (Join-Path $evidence 'done.json'))) { throw 'The probe did not finish its observation window' }
        Stage 'measurement_finished'
        if ($connection) {
            # Notify the Mac before CSV processing, log reads, or compression.
            $receiptReady = Read-JsonFile (Join-Path $evidence 'ready.json')
            $receiptDone = Read-JsonFile (Join-Path $evidence 'done.json')
            $receipt = @{protocol = $config.protocol; run_id = $runId; condition = $Condition
                ready = $receiptReady; done = $receiptDone
                ready_sha256 = (Get-EvidenceHash (Join-Path $evidence 'ready.json'))
                done_sha256 = (Get-EvidenceHash (Join-Path $evidence 'done.json'))}
            Invoke-PairRequest $connection ('/client/observed/' + $runId) 'Post' $receipt | Out-Null
            Stage 'observation_receipt_sent'
            Write-Host '12 outcomes recorded. Waiting for the Mac to stop guest load before collecting logs.'
            $releaseWatch = [System.Diagnostics.Stopwatch]::StartNew()
            while ($releaseWatch.ElapsedMilliseconds -lt 180000) {
                $phase = Invoke-PairRequest $connection '/client/phase'
                if ($phase.state -eq 'failed') { throw ('Mac stopped the experiment: ' + $phase.error) }
                if ($phase.state -eq 'collecting' -and $phase.id -eq $runId) { break }
                Start-Sleep -Seconds 1
            }
            if ($phase.state -ne 'collecting' -or $phase.id -ne $runId) { throw 'The Mac did not release load for archive collection' }
            Stage 'load_released_for_collection'
            Write-Host 'Guest load released. Collecting diagnostic files.'
        }
    } catch {
        $controllerError = $_.Exception.Message
        Stage 'controller_error' $controllerError
        Write-Host ('Measurement diagnostic: ' + $controllerError)
        if ($connection) {
            try { Invoke-PairRequest $connection ('/client/error/' + $runId) 'Post' @{error = $controllerError} | Out-Null } catch { }
        }
    }

    if (Test-Path -LiteralPath (Join-Path $evidence 'ready.json')) { $ready = Read-JsonFile (Join-Path $evidence 'ready.json') }
    Stage 'archive_preparation_started'
    $rows = @{}
    $instrumentationErrors = @()
    if (Test-Path -LiteralPath (Join-Path $evidence 'events.jsonl')) {
        foreach ($line in (Get-Content -LiteralPath (Join-Path $evidence 'events.jsonl') -Encoding UTF8)) {
            if (-not $line.Trim()) { continue }
            try {
                $row = $line | ConvertFrom-Json
                $number = [int]$row.seq
                if ($number -lt 1 -or $number -gt $count -or $rows.ContainsKey($number)) { throw 'Duplicate or invalid sequence number' }
                $rows[$number] = $row
            } catch { $instrumentationErrors += $_.Exception.Message }
        }
    }
    $normalized = @()
    for ($i = 1; $i -le $count; $i++) {
        $row = $rows[$i]
        $normalized += [pscustomobject][ordered]@{
            seq = $i; planned_offset_ms = ($i - 1) * $period
            status = $(if ($row) { $row.status } else { 'unobserved' })
            available = $(if ($row) { [bool]$row.available } else { $false })
            latency_ms = $(if ($row) { $row.latency_ms } else { $null })
            operation_ms = $(if ($row) { $row.operation_ms } else { $null })
            start_delay_ms = $(if ($row) { $row.start_delay_ms } else { $null })
        }
    }
    $editorCleanup = $null
    if ($connection -and $connection.require_editor_cleanup) {
        try { $editorCleanup = Stop-OwnedProbeEditor $CodePath $probeProfileDir }
        catch { $editorCleanup = @{verified = $false; error = $_.Exception.Message} }
        Write-JsonFile (Join-Path $export 'editor_cleanup.json') $editorCleanup
    }
    $successful = @($normalized | Where-Object { $_.available }).Count
    $completedLatencies = @($normalized | Where-Object { $_.status -in @('ok','late_completion') } | ForEach-Object { [double]$_.latency_ms })
    $fatal = Test-Path -LiteralPath (Join-Path $evidence 'fatal.json')
    $done = Test-Path -LiteralPath (Join-Path $evidence 'done.json')
    $doneInfo = $null
    if ($done) { $doneInfo = Read-JsonFile (Join-Path $evidence 'done.json') }
    $identityValid = ($prepared -and $prepared.run_id -eq $runId -and $goUtc -and $ready -and $ready.run_id -eq $runId -and $ready.probes -eq $count -and
        $ready.deadline_ms -eq $deadline -and $ready.period_ms -eq $period -and
        $doneInfo -and $doneInfo.run_id -eq $runId -and $doneInfo.recorded_probes -eq $count)
    $summary = [ordered]@{
        protocol = $config.protocol; run_id = $runId; condition = $Condition
        launch_at_utc = $launchUtc; collected_at_utc = [DateTime]::UtcNow.ToString('o')
        startup_readiness_ms = $startupMs; startup_scope = 'before additional VM load'; go_at_utc = $goUtc
        prepared_seen = [bool]$prepared; controller_error = $controllerError; planned_probes = $count; recorded_probes = $rows.Count
        successful_within_deadline = $successful; not_confirmed_within_deadline = $count - $successful
        missing_outcomes = $count - $rows.Count
        deadline_ms = $deadline; period_ms = $period
        confirmation_percent = [math]::Round(100.0 * $successful / $count, 2)
        completed_operation_p95_ms = (Percentile95 $completedLatencies)
        ready_seen = [bool]$ready; extension_finished = $done; fatal_seen = $fatal
        instrumentation_errors = @($instrumentationErrors)
        measurement_valid = ([bool]$identityValid -and -not $controllerError -and -not $fatal -and $instrumentationErrors.Count -eq 0 -and $done -and $rows.Count -eq $count)
        scope = 'VS Code open/show/edit/save API acknowledgement and saved file verification; no login or human UI perception probe'
    }
    if ($ready) { $summary['editor_version'] = $ready.editor_version }
    if ($editorCleanup) { $summary['editor_cleanup_verified'] = [bool]$editorCleanup.verified }
    $normalized | Export-Csv -LiteralPath (Join-Path $export 'probes.csv') -NoTypeInformation -Encoding UTF8
    Write-JsonFile (Join-Path $export 'summary.json') $summary
    if (Test-Path -LiteralPath $evidence) {
        Get-ChildItem -LiteralPath $evidence -File | Copy-Item -Destination $export
    }
    if (Test-Path -LiteralPath (Join-Path $workspace 'control.txt')) {
        Copy-Item -LiteralPath (Join-Path $workspace 'control.txt') -Destination (Join-Path $export 'control_at_collection.txt')
    }
    if (Test-Path -LiteralPath (Join-Path $workspace 'go.json')) { Copy-Item -LiteralPath (Join-Path $workspace 'go.json') -Destination $export }
    $logIndex = @()
    $logFiles = @()
    foreach ($name in @('editor_stdout.log','editor_stderr.log')) {
        $candidate = Join-Path $base $name
        if (Test-Path -LiteralPath $candidate) { $logFiles += Get-Item -LiteralPath $candidate }
    }
    $logs = Join-Path $probeProfileDir 'logs'
    if (Test-Path -LiteralPath $logs) { $logFiles += @(Get-ChildItem -LiteralPath $logs -Recurse -File -ErrorAction SilentlyContinue | Where-Object { $_.Extension -in @('.log','.txt') } | Select-Object -First 24) }
    $logNumber = 0
    foreach ($file in $logFiles) {
        $logNumber++
        try {
            $content = (Get-Content -LiteralPath $file.FullName -Encoding UTF8 -Tail 500 -ErrorAction Stop) -join "`n"
            if ($content.Length -gt 32768) { $content = $content.Substring($content.Length - 32768) }
            $safeName = 'editor_log_' + $logNumber.ToString('00') + '.txt'
            [IO.File]::WriteAllText((Join-Path $export $safeName),$content,(New-Object Text.UTF8Encoding($false)))
            $logIndex += @{source = $file.FullName; exported_as = $safeName}
        } catch { $logIndex += @{source = $file.FullName; error = $_.Exception.Message} }
    }
    Write-JsonFile (Join-Path $export 'editor_log_index.json') $logIndex
    $archive = $OutputZip
    if (-not $archive) { throw 'An output archive path is required' }
    Compress-Archive -Path (Join-Path $export '*') -DestinationPath $archive
    Write-Host ''
    Write-Host ('Measurement valid: {0}' -f $summary.measurement_valid)
    Write-Host ('Confirmed within 2 seconds: {0}/{1} ({2}%)' -f $successful, $count, $summary.confirmation_percent)
    Write-Host ('Completed operation p95, ms: {0}' -f $summary.completed_operation_p95_ms)
    Write-Host ('Saved: {0}' -f $archive)
    if (-not $summary.measurement_valid) {
        Write-Host 'The pilot needs inspection before interpreting availability. Send the archive including the diagnostic files.'
        exit 2
    }
} catch {
    $failure = $_.Exception.Message
    Write-Host ('ERROR: ' + $failure)
    if ($connection -and $RunId) { try { Invoke-PairRequest $connection ('/client/error/' + $RunId) 'Post' @{error = $failure} | Out-Null } catch { } }
    exit 1
}
