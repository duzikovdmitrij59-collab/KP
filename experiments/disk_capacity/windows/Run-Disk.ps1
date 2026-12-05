param([string]$ConnectionPath = '', [switch]$Cleanup)
$ErrorActionPreference = 'Stop'

$admin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
    $arg = '-NoProfile -ExecutionPolicy Bypass -File "'+$PSCommandPath+'"'
    if ($Cleanup) { $arg += ' -Cleanup' }
    if ($ConnectionPath) { $arg += ' -ConnectionPath "'+$ConnectionPath+'"' }
    Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList $arg -Wait
    exit
}
. (Join-Path $PSScriptRoot 'Pool.ps1')
. (Join-Path $PSScriptRoot 'Owned-Editor.ps1')

function Api([string]$Path, $Value = $null) {
    if ($Path -notmatch '^/client/[a-z0-9_/]+$') { throw 'Unexpected controller route' }
    for ($attempt=0; $attempt -lt 3; $attempt++) {
        try {
            $apiOptions = @{Uri=($script:Connection.api+$Path); Headers=@{Authorization=('Bearer '+$script:Connection.token)}; TimeoutSec=20; Method='Get'}
            if ($null -ne $Value) {
                $apiOptions.Method='Post'; $apiOptions.ContentType='application/json; charset=utf-8'
                $apiOptions.Body=[Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -InputObject $Value -Depth 30))
            }
            return Invoke-RestMethod @apiOptions
        } catch {
            $status=0
            if ($_.Exception.PSObject.Properties['Response'] -and $_.Exception.Response) { $status=[int]$_.Exception.Response.StatusCode }
            if ($attempt -eq 2 -or $status -in @(400,401,403,404,409,413,422)) { throw }
            Start-Sleep -Seconds 1
        }
    }
}

function Send-Diagnostics([string]$Zip) {
    if ((Get-Item -LiteralPath $Zip).Length -gt 8MB) { throw 'Diagnostics exceed 8 MiB; the Windows backup ZIP has been retained' }
    for ($attempt=0;$attempt -lt 3;$attempt++) {
        try {
            $r=Invoke-RestMethod -Uri ($script:Connection.api+'/client/diagnostics') -Method Post -InFile $Zip -ContentType 'application/zip' -TimeoutSec 30 -Headers @{Authorization=('Bearer '+$script:Connection.token)}
            if (-not $r.saved -or $r.sha256 -ne (Get-FileHash -LiteralPath $Zip -Algorithm SHA256).Hash.ToLowerInvariant()) { throw 'Mac did not confirm the diagnostics checksum' }
            return $r
        } catch { if($attempt -eq 2){throw};Start-Sleep -Seconds 1 }
    }
}

function Assert-CurrentClient($Phase) {
    if ($Phase.protocol -ne 'cw-disk-capacity-v1' -or $Phase.client_revision -ne 5 -or $Phase.session_id -ne $script:Connection.id) {
        throw 'Download and extract the NEW Windows ZIP from the current Mac terminal; do not reuse an older Windows package'
    }
    if ($Phase.state -ne 'waiting') { throw ('This Mac session is already running or finished: '+$Phase.state+'. Start a new series on Mac.') }
}

function Repair-OwnedPools {
    $runs=Join-Path $env:LOCALAPPDATA 'Coursework\DiskCapacity\runs'
    foreach ($manifest in @(Get-ChildItem -LiteralPath $runs -Filter 'pool-owner.json' -Recurse -ErrorAction SilentlyContinue)) {
        $candidate=Read-JsonFile $manifest.FullName
        Assert-PoolOwner $candidate
        if (-not (Test-Path -LiteralPath $candidate.image)) { continue }
        $editor=Join-Path $candidate.base 'active-editor.json'
        if (Test-Path -LiteralPath $editor) {
            $e=Read-JsonFile $editor
            $prefix=[IO.Path]::GetFullPath([string]$candidate.base).TrimEnd([IO.Path]::DirectorySeparatorChar)+[IO.Path]::DirectorySeparatorChar
            if (-not [IO.Path]::GetFullPath([string]$e.profile).StartsWith($prefix,[StringComparison]::OrdinalIgnoreCase)) { throw 'The old editor profile is outside its owned experiment directory' }
            if (-not (Stop-OwnedProbeEditor $e.code $e.profile).verified) { throw 'The old isolated editor did not stop; its VHD has been retained' }
        }
        $answer=Close-DiskPool $candidate
        Write-JsonFile (Join-Path $candidate.base 'recovery_cleanup.json') $answer
        Write-Host ('Removed an interrupted experiment VHD: '+$candidate.id)
    }
}

function Wait-Stage([string]$Id,[string]$State) {
    $watch=[Diagnostics.Stopwatch]::StartNew()
    while ($watch.Elapsed.TotalSeconds -lt 360) {
        $p=Api '/client/phase'
        if ($p.state -eq 'failed') { throw ('Mac stopped: '+$p.error) }
        if ($p.id -eq $Id -and $p.state -eq $State) { return $p }
        Start-Sleep -Milliseconds 500
    }
    throw ('Controller timed out before '+$State)
}

function Find-Code {
    $candidates=@((Join-Path $env:LOCALAPPDATA 'Programs\Microsoft VS Code\Code.exe'),(Join-Path $env:ProgramFiles 'Microsoft VS Code\Code.exe'))
    foreach ($p in $candidates) { if (Test-Path -LiteralPath $p -PathType Leaf) { return (Resolve-Path -LiteralPath $p).Path } }
    throw 'Install the normal VS Code desktop version in this Windows VM'
}

function Stop-ActiveEditor {
    if ($script:ActiveProfile) {
        $answer=Stop-OwnedProbeEditor $script:Code $script:ActiveProfile
        if (-not $answer.verified) { throw 'The isolated probe editor is still running' }
        $script:ActiveProfile=$null
        return $answer
    }
    return @{verified=$true; remaining_count=0; scope='No active test editor'}
}

function Read-DiskCompletion([string]$Path,[string]$PhaseId) {
    $done=Read-JsonFile $Path
    foreach($field in @('protocol','phase_id','outcomes','outstanding_operation')) {
        if (-not $done.PSObject.Properties[$field]) { throw ('Incomplete measurement record: missing '+$field+'. Original JSON has been retained.') }
    }
    if ($done.protocol -ne 'cw-disk-capacity-v1' -or $done.phase_id -ne $PhaseId -or $done.outstanding_operation -isnot [bool] -or @($done.outcomes).Count -ne 12) { throw 'Measurement identity, outcome count or pending-operation flag differs' }
    for($i=0;$i -lt 12;$i++) {
        $row=$done.outcomes[$i]
        foreach($field in @('seq','status','available')) { if(-not $row.PSObject.Properties[$field]) { throw ('Incomplete operation record: '+$field) } }
        if ($row.seq -ne ($i+1) -or $row.available -isnot [bool] -or $row.status -notin @('ok','late_completion','operation_error','timeout','missed_deadline','previous_operation_pending')) { throw 'Unexpected scheduled operation record' }
    }
    return $done
}

function Run-Phase($Pool,$Phase) {
    Write-Host ('Phase '+$Phase.index+'/8: '+$Phase.condition)
    $phaseRoot=New-PoolPhase $Pool $Phase.id
    $project=Join-Path $phaseRoot 'project'
    $out=Join-Path $Pool.base ('phase_'+$Phase.id)
    New-Item -ItemType Directory -Path $out | Out-Null
    $evidence=Join-Path $out 'evidence'
    New-Item -ItemType Directory -Path $evidence | Out-Null
    $profile=Join-Path $out 'profile';$extensions=Join-Path $out 'empty-extensions'
    New-Item -ItemType Directory -Path (Join-Path $profile 'User'),$extensions | Out-Null
    Write-JsonFile (Join-Path $profile 'User\settings.json') @{
        'update.mode'='none'; 'extensions.autoUpdate'=$false; 'extensions.autoCheckUpdates'=$false
        'telemetry.telemetryLevel'='off'; 'workbench.enableExperiments'=$false; 'workbench.startupEditor'='none'
        'window.restoreWindows'='none'; 'security.workspace.trust.enabled'=$false; 'files.autoSave'='off'
        'files.trimFinalNewlines'=$false; 'files.trimTrailingWhitespace'=$false; 'files.insertFinalNewline'=$false
        'editor.formatOnSave'=$false; 'editor.wordWrap'='off'
        'files.eol'="`n"; 'files.encoding'='utf8'
    }
    $config=Join-Path $out 'probe.json'
    Write-JsonFile $config @{protocol='cw-disk-capacity-v1';phase_id=$Phase.id;project=$project;evidence=$evidence}
    $script:ActiveProfile=$profile
    Write-JsonFile (Join-Path $Pool.base 'active-editor.json') @{code=$script:Code;profile=$profile}
    $env:CW_DISK_CONFIG=$config
    $launchArguments='--new-window --user-data-dir="'+$profile+'" --extensions-dir="'+$extensions+'" --extensionDevelopmentPath="'+(Join-Path $PSScriptRoot 'extension')+'" "'+$project+'"'
    Start-Process -FilePath $script:Code -ArgumentList $launchArguments -RedirectStandardOutput (Join-Path $out 'editor_stdout.log') -RedirectStandardError (Join-Path $out 'editor_stderr.log') | Out-Null
    $watch=[Diagnostics.Stopwatch]::StartNew()
    while (-not (Test-Path -LiteralPath (Join-Path $evidence 'prepared.json'))) {
        $state=Api '/client/phase'
        if ($state.state -eq 'failed') { throw ('Mac stopped: '+$state.error) }
        if (Test-Path -LiteralPath (Join-Path $evidence 'fatal.json')) { throw (Get-Content -LiteralPath (Join-Path $evidence 'fatal.json') -Raw) }
        if ($watch.Elapsed.TotalSeconds -gt 180) { throw 'VS Code warmup timed out before filling the pool' }
        Start-Sleep -Milliseconds 250
    }
    $prepared=Read-JsonFile (Join-Path $evidence 'prepared.json')
    Api ('/client/prepared/'+$Phase.id) $prepared | Out-Null
    $fill=Wait-Stage $Phase.id 'fill'
    $load=Set-DiskLoad $Pool $Phase.id @($fill.operations)
    Write-JsonFile (Join-Path $out 'load.json') $load
    Api ('/client/loaded/'+$Phase.id) $load | Out-Null
    $null=Wait-Stage $Phase.id 'go'
    Write-JsonFile (Join-Path $evidence 'go.json') @{phase_id=$Phase.id}
    $watch.Restart()
    while (-not (Test-Path -LiteralPath (Join-Path $evidence 'done.json'))) {
        $state=Api '/client/phase'
        if ($state.state -eq 'failed') { throw ('Mac stopped: '+$state.error) }
        if (Test-Path -LiteralPath (Join-Path $evidence 'fatal.json')) { throw (Get-Content -LiteralPath (Join-Path $evidence 'fatal.json') -Raw) }
        if ($watch.Elapsed.TotalSeconds -gt 100) { throw 'The editor did not record all twelve scheduled outcomes' }
        Start-Sleep -Seconds 1
    }
    $done=Read-DiskCompletion (Join-Path $evidence 'done.json') $Phase.id
    $volumeAtEnd=Get-PoolInfo $Pool
    $closed=Stop-ActiveEditor
    $result=@{protocol='cw-disk-capacity-v1'; phase_id=$Phase.id; prepared=$prepared; outcomes=@($done.outcomes)
        outstanding_operation=[bool]$done.outstanding_operation; editor_cleanup=$closed
        load=$load; volume_at_end=$volumeAtEnd; config=(Read-JsonFile $config)}
    Write-JsonFile (Join-Path $Pool.base ('export\'+$Phase.id+'.json')) $result
    Api ('/client/result/'+$Phase.id) $result | Out-Null
    $after=Remove-PoolPhase $Pool $Phase.id
    Write-JsonFile (Join-Path $Pool.base ('export\'+$Phase.id+'_cleaned.json')) @{volume=$after;verified=$true}
    Api ('/client/cleaned/'+$Phase.id) @{volume=$after;verified=$true} | Out-Null
    Write-Host ('Saved '+$Phase.id+': '+@($done.outcomes | Where-Object {$_.available}).Count+'/12 within 2 seconds')
}

function Invoke-DiskExperiment {
$script:ActiveProfile=$null
$script:Code=$null
$Pool=$null
$script:Connection=$null
$errorText=$null
$errorDetail=$null
$invocation=[Guid]::NewGuid().ToString('N').Substring(0,8)
$diagnosticBase=Join-Path $env:LOCALAPPDATA ('Coursework\DiskCapacity\clients\'+[DateTime]::UtcNow.ToString('yyyyMMdd_HHmmss')+'_'+$invocation)
New-Item -ItemType Directory -Path $diagnosticBase -Force | Out-Null
try {
    foreach ($name in @('Get-DiskImage','Get-Disk','Get-Volume','Get-Partition')) { Get-Command $name -ErrorAction Stop | Out-Null }
    if ($Cleanup) {
        Repair-OwnedPools
        return
    }
    if (-not $ConnectionPath) { $ConnectionPath=Join-Path $PSScriptRoot 'connection.json' }
    $connection=Read-JsonFile $ConnectionPath
    if ($connection.api -ne 'http://192.168.64.1:8120' -or $connection.token -notmatch '^[a-f0-9]{48}$' -or $connection.id -notmatch '^[0-9]{8}_[0-9]{6}_[a-f0-9]{8}$') { throw 'Invalid disk experiment connection' }
    if (-not $connection.PSObject.Properties['client_revision'] -or $connection.client_revision -ne 5 -or $connection.protocol -ne 'cw-disk-capacity-v1') { throw 'Use the NEW Windows ZIP downloaded from the v5 Mac launcher' }
    $script:Connection=$connection
    Assert-CurrentClient (Api '/client/phase')
    $script:Code=Find-Code
    if ($env:VSCODE_PORTABLE -or (Test-Path -LiteralPath (Join-Path (Split-Path $script:Code -Parent) 'data'))) { throw 'Use an installed VS Code; portable mode overrides isolation' }
    Repair-OwnedPools
    Write-Host 'Creating a fixed 1280 MiB test VHD. Only this data volume will be filled.'
    $Pool=New-DiskPool $script:Connection.id
    New-Item -ItemType Directory -Path (Join-Path $Pool.base 'export') | Out-Null
    $info=Get-PoolInfo $Pool
    $os=Get-CimInstance Win32_OperatingSystem
    $system=@{protocol='cw-disk-capacity-v1';client_revision=5;session_id=$script:Connection.id
        windows_version=$os.Version; windows_architecture=$os.OSArchitecture; powershell_version=$PSVersionTable.PSVersion.ToString()
        logical_processors=([Environment]::ProcessorCount); ram_bytes=[long](Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory
        code_version=(Get-Item -LiteralPath $script:Code).VersionInfo.FileVersion; pool=$info; system_disk_free_bytes=(Get-SystemFreeBytes)}
    Write-JsonFile (Join-Path $Pool.base 'export\system.json') $system
    Api '/client/connect' $system | Out-Null
    $seen=@{}
    $overall=[Diagnostics.Stopwatch]::StartNew()
    while ($overall.Elapsed.TotalMinutes -lt 35) {
        $p=Api '/client/phase'
        if ($p.state -eq 'failed') { throw ('Mac stopped the series: '+$p.error) }
        if ($p.state -eq 'finish') { break }
        if ($p.state -eq 'prepare' -and -not $seen.ContainsKey([string]$p.id)) {
            Run-Phase $Pool $p
            $seen[[string]$p.id]=$true
        } else { Start-Sleep -Seconds 1 }
    }
    if ($p.state -ne 'finish') { throw 'The series exceeded its time limit' }
} catch {
    $errorText=$_.Exception.ToString()
    $errorDetail=@{error=$errorText;position=$_.InvocationInfo.PositionMessage;script_stack=$_.ScriptStackTrace;client_revision=5}
    Write-Host ('ERROR: '+$errorText)
    if ($script:Connection) { try { Api '/client/error' $errorDetail | Out-Null } catch {} }
} finally {
    if (-not $Cleanup) {
        $cleanupResult=@{verified=$true;vhd_removed=$true;not_created=$true}
        try {
            $null=Stop-ActiveEditor
            if (-not $Pool -and $script:Connection) {
                $owner=Join-Path $env:LOCALAPPDATA ('Coursework\DiskCapacity\runs\'+$script:Connection.id+'\pool-owner.json')
                if (Test-Path -LiteralPath $owner) { $Pool=Read-JsonFile $owner }
            }
            if ($Pool) { $cleanupResult=Close-DiskPool $Pool }
        } catch { $cleanupResult=@{verified=$false;vhd_removed=$false;error=$_.Exception.ToString()}; Write-Host 'Cleanup needs attention. Run Cleanup-Disk.cmd.' }
        $uploaded=$false
        try {
            $export=$diagnosticBase
            if ($Pool) {
                $originalExport=Join-Path $Pool.base 'export'
                if (Test-Path -LiteralPath $originalExport) { Get-ChildItem -LiteralPath $originalExport -File | Copy-Item -Destination $export }
            }
            Write-JsonFile (Join-Path $export 'cleanup.json') $cleanupResult
            Write-JsonFile (Join-Path $export 'client_error.json') @{error=$errorText;detail=$errorDetail;client_revision=5;invocation=$invocation}
            if ($Pool) {
            Get-ChildItem -LiteralPath $Pool.base -File | Where-Object {$_.Extension -eq '.txt' -or $_.Name -like '*.process.json' -or $_.Name -eq 'pool-owner.json'} | Copy-Item -Destination $export
            foreach ($phaseFolder in @(Get-ChildItem -LiteralPath $Pool.base -Directory -Filter 'phase_*')) {
                $logs=Join-Path $export ('logs\'+$phaseFolder.Name)
                New-Item -ItemType Directory -Path $logs -Force | Out-Null
                foreach ($name in @('editor_stdout.log','editor_stderr.log','probe.json','load.json')) {
                    $file=Join-Path $phaseFolder.FullName $name
                    if (Test-Path -LiteralPath $file -PathType Leaf) { Copy-Item -LiteralPath $file -Destination $logs }
                }
                $raw=Join-Path $phaseFolder.FullName 'evidence'
                if (Test-Path -LiteralPath $raw -PathType Container) { Copy-Item -LiteralPath $raw -Destination $logs -Recurse }
                $editorLogs=Join-Path $phaseFolder.FullName 'profile\logs'
                if (Test-Path -LiteralPath $editorLogs -PathType Container) { Copy-Item -LiteralPath $editorLogs -Destination (Join-Path $logs 'editor_logs') -Recurse }
            }
            }
            $zip=Join-Path ([Environment]::GetFolderPath('Desktop')) ('disk_capacity_windows_'+[DateTime]::UtcNow.ToString('yyyyMMdd_HHmmss')+'_'+$invocation+'.zip')
            Compress-Archive -Path (Join-Path $export '*') -DestinationPath $zip
            Write-Host ('Saved Windows diagnostics: '+$zip)
            if ($script:Connection) { $null=Send-Diagnostics $zip;$uploaded=$true;Write-Host 'Windows diagnostics were copied into the Mac result archive.' }
        } catch { Write-Host ('Diagnostics transfer needs attention: '+$_.Exception.Message+'. Keep the Windows backup ZIP.') }
        if ($script:Connection) { try { Api '/client/finished' @{cleanup=$cleanupResult;error=$errorText;diagnostics_uploaded=$uploaded} | Out-Null } catch { Write-Host 'Mac did not receive the final cleanup receipt; keep the Windows ZIP.' } }
    }
}
}

$mutex=New-Object Threading.Mutex($false,'Local\CourseworkDiskCapacity')
$held=$false
try {
    try { $held=$mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $held=$true }
    if (-not $held) { Write-Host 'Another disk experiment or cleanup is already running. Keep that window open.' }
    else { Invoke-DiskExperiment }
} finally {
    if ($held) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
Read-Host 'Finished. Press Enter to close'
