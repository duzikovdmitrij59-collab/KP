import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

PWSH=os.environ.get('CW_TEST_PWSH') or shutil.which('pwsh')
WINDOWS=Path(__file__).resolve().parents[1]/'windows'


@unittest.skipUnless(PWSH,'optional PowerShell fixture runtime is not installed')
class WindowsSeriesTests(unittest.TestCase):
    def test_only_the_exact_isolated_profile_is_closed_and_other_editors_remain(self):
        with tempfile.TemporaryDirectory() as name:
            root=Path(name);module=root/'Owned-Editor.ps1';shutil.copy2(WINDOWS/'Owned-Editor.ps1',module)
            script=root/'check.ps1'
            script.write_text(r'''
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Owned-Editor.ps1')
$code = Join-Path $PSScriptRoot 'Code.exe'
$profile = Join-Path $PSScriptRoot 'profile with spaces'
$script:processes = @(
    [pscustomobject]@{ProcessId=101;ExecutablePath=$code;CommandLine=('Code.exe --user-data-dir="'+$profile+'" --new-window')},
    [pscustomobject]@{ProcessId=102;ExecutablePath=$code;CommandLine=('Code.exe --user-data-dir="'+$profile+'-other"')},
    [pscustomobject]@{ProcessId=103;ExecutablePath=(Join-Path $PSScriptRoot 'Foreign.exe');CommandLine=('--user-data-dir="'+$profile+'"')},
    [pscustomobject]@{ProcessId=104;ExecutablePath=$code;CommandLine=$null}
)
function Get-CimInstance($ClassName,$Filter,$ErrorAction) {
    if ($Filter -match '^ProcessId = (\d+)$') { return @($script:processes | Where-Object { $_.ProcessId -eq [int]$Matches[1] }) }
    return $script:processes
}
function Start-Sleep { }
$script:stopped = @()
function Stop-ProbeProcessTree([int]$ProcessId) {
    $script:stopped += $ProcessId
    $script:processes = @($script:processes | Where-Object { $_.ProcessId -ne $ProcessId })
}
$result = Stop-OwnedProbeEditor $code $profile
if (-not $result.verified -or $script:stopped.Count -ne 1 -or $script:stopped[0] -ne 101) { throw 'Ownership guard failed' }
if (@($script:processes).Count -ne 3) { throw 'An unrelated editor was touched' }
Write-Output 'Exact-profile cleanup fixture: passed'
''')
            completed=subprocess.run([PWSH,'-NoLogo','-NoProfile','-File',str(script)],text=True,capture_output=True,timeout=20)
            self.assertEqual(completed.returncode,0,completed.stdout+completed.stderr)

    def controller(self,minutes=150):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);root=Path(temp.name)
        shutil.copy2(WINDOWS/'Run-Comparison.ps1',root/'Run-Comparison.ps1')
        (root/'connection.json').write_text(json.dumps({'session':'fixture_series_1234','session_timeout_minutes':minutes}))
        (root/'Client-Api.ps1').write_text(r'''
function Read-PairConnection([string]$Path) { return Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json }
function Invoke-PairRequest($Connection,[string]$Path,[string]$Method='Get',$Json=$null,[string]$File='', [int]$Timeout=20) {
    if ($Path -eq '/client/connect') { return @{connected=$true} }
    if ($Path -eq '/client/phase') {
        if ($script:phaseIndex -ge 8) { return @{state='finished'} }
        $identity = 'without_pattern_fixture_' + $script:phaseIndex
        return @{state='prepare';id=$identity;condition='without_pattern';label='fixture';index=($script:phaseIndex+1);total=8}
    }
    if ($Path -like '/client/result/*') {
        if (-not (Test-Path -LiteralPath $File)) { throw 'Missing child archive' }
        Add-Content -LiteralPath (Join-Path $PSScriptRoot 'uploads.txt') -Value $Path
        $script:phaseIndex++
        return @{saved=$true}
    }
    if ($Path -like '/client/error/*') { return @{saved=$true} }
    throw ('Unexpected fixture route: '+$Path)
}
''')
        (root/'run.ps1').write_text(r'''
$ErrorActionPreference = 'Stop'
$env:LOCALAPPDATA = Join-Path $PSScriptRoot 'local'
$script:phaseIndex = 0
function Start-Sleep { }
function powershell.exe {
    $arguments = @($args)
    $position = [Array]::IndexOf($arguments,'-OutputZip')
    if ($position -lt 0) { throw 'Child arguments were lost' }
    [IO.File]::WriteAllText($arguments[$position+1],'fixture archive; not a native measurement')
}
. (Join-Path $PSScriptRoot 'Run-Comparison.ps1')
exit $LASTEXITCODE
''')
        completed=subprocess.run([PWSH,'-NoLogo','-NoProfile','-File',str(root/'run.ps1')],text=True,capture_output=True,timeout=20)
        lines=(root/'uploads.txt').read_text(encoding='utf-8-sig').splitlines() if (root/'uploads.txt').exists() else []
        return completed,lines

    def test_windows_controller_collects_eight_unique_phases_with_one_connection(self):
        completed,lines=self.controller()
        self.assertEqual(completed.returncode,0,completed.stdout+completed.stderr)
        self.assertEqual(len(lines),8);self.assertEqual(len(set(lines)),8)

    def test_invalid_remote_session_timeout_is_rejected_before_measurement(self):
        completed,lines=self.controller(minutes=999)
        self.assertNotEqual(completed.returncode,0)
        self.assertEqual(lines,[])


if __name__=='__main__':unittest.main()
