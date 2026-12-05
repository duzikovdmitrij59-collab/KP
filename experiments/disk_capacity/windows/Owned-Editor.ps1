function Test-OwnedProbeProcess($Process, [string]$CodePath, [string]$ProfilePath) {
    if (-not $Process -or -not $Process.ExecutablePath -or -not $Process.CommandLine) { return $false }
    if ([int]$Process.ProcessId -le 0) { return $false }
    if ([IO.Path]::GetFullPath([string]$Process.ExecutablePath) -ine [IO.Path]::GetFullPath($CodePath)) { return $false }
    if ($ProfilePath.Contains('"')) { throw 'Unexpected quote in profile path' }
    $profile = [regex]::Escape([IO.Path]::GetFullPath($ProfilePath))
    $pattern = '(?i)(?:^|\s)--user-data-dir(?:=|\s+)(?:"' + $profile + '"|' + $profile + ')(?=\s|$)'
    return ([string]$Process.CommandLine -match $pattern)
}

function Get-OwnedProbeProcesses([string]$CodePath, [string]$ProfilePath) {
    return @(Get-CimInstance Win32_Process -Filter "Name = 'Code.exe'" -ErrorAction Stop |
        Where-Object { Test-OwnedProbeProcess $_ $CodePath $ProfilePath })
}

function Stop-ProbeProcessTree([int]$ProcessId) {
    $taskkill = Join-Path $env:SystemRoot 'System32\taskkill.exe'
    if (-not (Test-Path -LiteralPath $taskkill -PathType Leaf)) { throw 'Windows taskkill was not found' }
    $ErrorActionPreference = 'Continue'
    & $taskkill /PID $ProcessId /T /F 2>&1 | Out-Null
}

function Stop-OwnedProbeEditor([string]$CodePath, [string]$ProfilePath) {
    Start-Sleep -Seconds 2
    $stopped = @()
    foreach ($candidate in @(Get-OwnedProbeProcesses $CodePath $ProfilePath)) {
        $current = Get-CimInstance Win32_Process -Filter ('ProcessId = ' + [int]$candidate.ProcessId) -ErrorAction Stop
        if (-not (Test-OwnedProbeProcess $current $CodePath $ProfilePath)) { continue }
        Stop-ProbeProcessTree ([int]$candidate.ProcessId)
        $stopped += [int]$candidate.ProcessId
    }
    Start-Sleep -Milliseconds 500
    $remaining = @(Get-OwnedProbeProcesses $CodePath $ProfilePath)
    return @{verified = ($remaining.Count -eq 0); stopped_process_ids = $stopped
        remaining_count = $remaining.Count; scope = 'Only Code.exe with this exact isolated user-data-dir'}
}
