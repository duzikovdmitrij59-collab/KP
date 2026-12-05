$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Client-Api.ps1')
$id = ''
$connection = $null
try {
    $connection = Read-PairConnection (Join-Path $PSScriptRoot 'connection.json')
    $session = Join-Path $env:LOCALAPPDATA ('Coursework\AvailabilityPair\' + [string]$connection.session)
    New-Item -ItemType Directory -Force -Path $session | Out-Null
    Invoke-PairRequest $connection '/client/connect' 'Post' @{} | Out-Null
    Write-Host 'Connected. Keep this window open. The Mac will prepare each load condition.'
    $seen = @{}
    $minutes = 40
    if ($connection.PSObject.Properties.Name -contains 'session_timeout_minutes') {
        $minutes = [int]$connection.session_timeout_minutes
        if ($minutes -lt 40 -or $minutes -gt 180) { throw 'Invalid session timeout' }
    }
    $until = [DateTime]::UtcNow.AddMinutes($minutes)
    while ([DateTime]::UtcNow -lt $until) {
        $phase = Invoke-PairRequest $connection '/client/phase'
        if ($phase.state -eq 'finished') { Write-Host 'All planned measurements are collected on the Mac.'; exit 0 }
        if ($phase.state -eq 'failed') { throw ('Experiment stopped: ' + $phase.error) }
        if ($phase.state -eq 'prepare' -and -not $seen.ContainsKey([string]$phase.id)) {
            $id = [string]$phase.id
            if ($id -notmatch '^[a-z0-9_]{8,100}$') { throw 'Invalid phase identity' }
            $condition = [string]$phase.condition
            if ($condition -notin @('without_pattern','protected')) { throw 'Unexpected condition' }
            $seen[$id] = $true
            if ($phase.label) { Write-Host ('Phase {0}/{1}: {2}' -f $phase.index,$phase.total,$phase.label) }
            Write-Host ('Measuring condition: ' + $condition + '. Keep its test editor idle; load starts after preparation.')
            $zip = Join-Path $session ($id + '.zip')
            $ps = Join-Path $PSScriptRoot 'Measure-Phase.ps1'
            & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $ps -Condition $condition -RunId $id -OutputZip $zip -ConnectionPath (Join-Path $PSScriptRoot 'connection.json')
            if (-not (Test-Path -LiteralPath $zip -PathType Leaf)) { throw 'Measurement archive was not produced' }
            Invoke-PairRequest -Connection $connection -Path ('/client/result/' + $id) -Method 'Post' -File $zip -Timeout 45 | Out-Null
            Write-Host ('Uploaded: ' + $condition)
        }
        Start-Sleep -Seconds 1
    }
    throw 'The experiment session timed out'
} catch {
    $failure = $_.Exception.Message
    Write-Host ('ERROR: ' + $failure)
    if ($connection -and $id) { try { Invoke-PairRequest $connection ('/client/error/' + $id) 'Post' @{error = $failure} | Out-Null } catch { } }
    exit 1
}
