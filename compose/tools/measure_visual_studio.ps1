param(
    [Parameter(Mandatory=$true)][string]$Devenv,
    [Parameter(Mandatory=$true)][string]$Solution,
    [Parameter(Mandatory=$true)][string]$OutputArtifact,
    [string]$Configuration = 'Debug|Any CPU',
    [ValidateRange(1,100)][int]$Runs = 5,
    [ValidateRange(1,3600)][int]$TimeoutSeconds = 120,
    [string]$OutputDirectory = '.\vs-results',
    [string]$Phase = 'baseline'
)
$ErrorActionPreference = 'Stop'
foreach ($path in @($Devenv,$Solution)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "File not found: $path" }
}
if ([IO.Path]::GetFileName($Devenv) -ne 'devenv.com') { throw 'Use the full path to devenv.com' }
$Devenv = (Resolve-Path -LiteralPath $Devenv).Path
$Solution = (Resolve-Path -LiteralPath $Solution).Path
$artifactPath = [IO.Path]::GetFullPath($OutputArtifact)
$null = New-Item -ItemType Directory -Force -Path $OutputDirectory
$outDir = (Resolve-Path -LiteralPath $OutputDirectory).Path
$session = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssfffZ')
$records = @()
for ($i=1; $i -le $Runs; $i++) {
    $log = Join-Path $outDir ("build-{0}-{1}.log" -f $session,$i)
    $before = if (Test-Path -LiteralPath $artifactPath) { (Get-Item -LiteralPath $artifactPath).LastWriteTimeUtc } else { $null }
    $started = (Get-Date).ToUniversalTime()
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $arguments = '"{0}" /Rebuild "{1}" /Out "{2}"' -f $Solution,$Configuration,$log
    $process = Start-Process -FilePath $Devenv -ArgumentList $arguments -PassThru
    $finished = $process.WaitForExit($TimeoutSeconds * 1000)
    if (-not $finished) {
        & taskkill.exe /PID $process.Id /T /F | Out-Null
    }
    $watch.Stop()
    $process.Refresh()
    $code = if ($finished) { $process.ExitCode } else { $null }
    $after = if (Test-Path -LiteralPath $artifactPath) { (Get-Item -LiteralPath $artifactPath).LastWriteTimeUtc } else { $null }
    $fresh = ($null -ne $after -and ($null -eq $before -or $after -ne $before))
    $records += [pscustomobject]@{
        phase=$Phase; run=$i; started_utc=$started.ToString('o'); duration_s=$watch.Elapsed.TotalSeconds
        exit_code=$code; timed_out=(-not $finished); artifact_exists=($null -ne $after)
        artifact_updated=$fresh; successful=($finished -and $code -eq 0 -and $fresh); log=$log
    }
}
$records | Export-Csv -LiteralPath (Join-Path $outDir ("measurements-{0}.csv" -f $session)) -NoTypeInformation -Encoding UTF8
$records | Format-Table
