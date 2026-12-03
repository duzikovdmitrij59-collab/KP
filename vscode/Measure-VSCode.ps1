param([string]$CodePath = '')
$ErrorActionPreference = 'Stop'

function Write-JsonFile($Path, $Value) {
    $json = ConvertTo-Json -InputObject $Value -Depth 20
    $encoding = New-Object -TypeName System.Text.UTF8Encoding -ArgumentList @($false)
    [System.IO.File]::WriteAllText($Path, $json, $encoding)
}
function Read-JsonFile($Path) {
    return (Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json)
}
function Percentile95($Values) {
    $sorted = @($Values | Sort-Object)
    if ($sorted.Count -eq 0) { return $null }
    return [math]::Round([double]$sorted[[math]::Ceiling(0.95 * $sorted.Count) - 1], 3)
}

try {
    $candidates = @()
    if ($CodePath) { $candidates += $CodePath }
    $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\Microsoft VS Code\Code.exe')
    $candidates += (Join-Path $env:ProgramFiles 'Microsoft VS Code\Code.exe')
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
        throw 'Code.exe was not found. Run Measure-VSCode.ps1 -CodePath "C:\path\to\Code.exe".'
    }
    if ($env:VSCODE_PORTABLE -or (Test-Path -LiteralPath (Join-Path (Split-Path $CodePath -Parent) 'data'))) {
        throw 'Portable mode overrides profile isolation. Use a standard installed VS Code for this probe.'
    }

    $count = 24
    $period = 5000
    $deadline = 2000
    $runId = 'baseline_' + [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ') + '_' + [guid]::NewGuid().ToString('N').Substring(0,8)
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
        protocol = 'vscode-open-edit-save-v1'; run_id = $runId; condition = 'baseline'
        probes = $count; period_ms = $period; deadline_ms = $deadline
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
    Write-Host '24 probes, one every 5 seconds; deadline 2 seconds. Leave the test editor idle.'
    $launchUtc = [DateTime]::UtcNow.ToString('o')
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    Start-Process -FilePath $CodePath -ArgumentList $arguments | Out-Null
    $ready = $null
    $startupMs = $null
    $reported = -1
    $controllerLimitMs = 90000 + $count * $period + 10000
    while ($watch.ElapsedMilliseconds -lt $controllerLimitMs) {
        if (-not $ready -and (Test-Path -LiteralPath (Join-Path $evidence 'ready.json'))) {
            $ready = Read-JsonFile (Join-Path $evidence 'ready.json')
            $startupMs = $watch.ElapsedMilliseconds
            Write-Host ('VS Code control operations are ready after {0:N1} seconds.' -f ($startupMs / 1000))
        }
        if (Test-Path -LiteralPath (Join-Path $evidence 'fatal.json')) { break }
        if (Test-Path -LiteralPath (Join-Path $evidence 'done.json')) { break }
        if (-not $ready -and $watch.ElapsedMilliseconds -ge 90000) { break }
        $observed = 0
        if (Test-Path -LiteralPath (Join-Path $evidence 'events.jsonl')) {
            $observed = @(Get-Content -LiteralPath (Join-Path $evidence 'events.jsonl') -Encoding UTF8).Count
        }
        if ($ready -and $observed -ne $reported) {
            Write-Host ('Recorded: {0}/{1}' -f $observed, $count)
            $reported = $observed
        }
        Start-Sleep -Milliseconds 250
    }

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
    $successful = @($normalized | Where-Object { $_.available }).Count
    $completedLatencies = @($normalized | Where-Object { $_.status -in @('ok','late_completion') } | ForEach-Object { [double]$_.latency_ms })
    $fatal = Test-Path -LiteralPath (Join-Path $evidence 'fatal.json')
    $done = Test-Path -LiteralPath (Join-Path $evidence 'done.json')
    $doneInfo = $null
    if ($done) { $doneInfo = Read-JsonFile (Join-Path $evidence 'done.json') }
    $identityValid = ($ready -and $ready.run_id -eq $runId -and $ready.probes -eq $count -and
        $ready.deadline_ms -eq $deadline -and $ready.period_ms -eq $period -and
        $doneInfo -and $doneInfo.run_id -eq $runId -and $doneInfo.recorded_probes -eq $count)
    $summary = [ordered]@{
        protocol = $config.protocol; run_id = $runId; condition = 'baseline'
        launch_at_utc = $launchUtc; collected_at_utc = [DateTime]::UtcNow.ToString('o')
        startup_readiness_ms = $startupMs; planned_probes = $count; recorded_probes = $rows.Count
        successful_within_deadline = $successful; not_confirmed_within_deadline = $count - $successful
        missing_outcomes = $count - $rows.Count
        deadline_ms = $deadline; period_ms = $period
        confirmation_percent = [math]::Round(100.0 * $successful / $count, 2)
        completed_operation_p95_ms = (Percentile95 $completedLatencies)
        ready_seen = [bool]$ready; extension_finished = $done; fatal_seen = $fatal
        instrumentation_errors = @($instrumentationErrors)
        measurement_valid = ([bool]$identityValid -and -not $fatal -and $instrumentationErrors.Count -eq 0 -and $done -and $rows.Count -eq $count)
        scope = 'VS Code open/show/edit/save API acknowledgement and saved file verification; no login or human UI perception probe'
    }
    if ($ready) { $summary['editor_version'] = $ready.editor_version }
    $normalized | Export-Csv -LiteralPath (Join-Path $export 'probes.csv') -NoTypeInformation -Encoding UTF8
    Write-JsonFile (Join-Path $export 'summary.json') $summary
    if (Test-Path -LiteralPath $evidence) {
        Get-ChildItem -LiteralPath $evidence -File | Copy-Item -Destination $export
    }
    if (Test-Path -LiteralPath (Join-Path $workspace 'control.txt')) {
        Copy-Item -LiteralPath (Join-Path $workspace 'control.txt') -Destination (Join-Path $export 'control_at_collection.txt')
    }
    $archive = Join-Path ([Environment]::GetFolderPath('Desktop')) ($runId + '.zip')
    Compress-Archive -Path (Join-Path $export '*') -DestinationPath $archive
    Write-Host ''
    Write-Host ('Measurement valid: {0}' -f $summary.measurement_valid)
    Write-Host ('Confirmed within 2 seconds: {0}/{1} ({2}%)' -f $successful, $count, $summary.confirmation_percent)
    Write-Host ('Completed operation p95, ms: {0}' -f $summary.completed_operation_p95_ms)
    Write-Host ('Send this archive: {0}' -f $archive)
    if (-not $summary.measurement_valid) {
        Write-Host 'The pilot needs inspection before interpreting availability. Send the archive including the diagnostic files.'
        exit 2
    }
} catch {
    Write-Host ('ERROR: ' + $_.Exception.Message)
    exit 1
}
