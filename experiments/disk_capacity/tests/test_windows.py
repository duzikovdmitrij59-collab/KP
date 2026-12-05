import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import sys

PWSH=os.environ.get('CW_TEST_PWSH')or shutil.which('pwsh')
WINDOWS=Path(__file__).resolve().parents[1]/'windows'


@unittest.skipUnless(PWSH,'Set CW_TEST_PWSH to a PowerShell runtime for cross-platform fixtures')
class WindowsTests(unittest.TestCase):
    def run_fixture(self,text):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d)
            shutil.copy2(WINDOWS/'Pool.ps1',root/'Pool.ps1')
            shutil.copy2(WINDOWS/'Run-Disk.ps1',root/'Run-Disk.ps1')
            (root/'check.ps1').write_text("$ErrorActionPreference='Stop'\n"+text)
            r=subprocess.run([PWSH,'-NoLogo','-NoProfile','-File',str(root/'check.ps1')],capture_output=True,text=True,timeout=35,
                env={**os.environ,'CW_FIXTURE_PYTHON':sys.executable})
            self.assertEqual(r.returncode,0,r.stdout+r.stderr)

    def test_native_process_preserves_fast_exit_codes_output_and_timeout_diagnostics(self):
        self.run_fixture(r'''
. (Join-Path $PSScriptRoot 'Pool.ps1')
$child=Join-Path $PSScriptRoot 'child.py'
[IO.File]::WriteAllText($child,"import sys,time`nif sys.argv[1]=='wait': time.sleep(10)`nsys.stdout.buffer.write(b'x'*300000)`nsys.stderr.buffer.write(b'y'*300000)`nsys.exit(int(sys.argv[1]))`n")
foreach($name in @('fast1','fast2','fast3')){
    $r=Invoke-OwnedProcess $env:CW_FIXTURE_PYTHON ('"'+$child+'" 0') $PSScriptRoot $name 3000
    if($r.exit_code -ne 0 -or (Get-Item (Join-Path $PSScriptRoot ($name+'.stdout.txt'))).Length -ne 300000 -or (Get-Item (Join-Path $PSScriptRoot ($name+'.stderr.txt'))).Length -ne 300000){throw 'Successful fast child lost its code or output'}
}
$failed=$false
try{Invoke-OwnedProcess $env:CW_FIXTURE_PYTHON ('"'+$child+'" 7') $PSScriptRoot 'failed' 3000|Out-Null}catch{$failed=$true}
$r=Read-JsonFile (Join-Path $PSScriptRoot 'failed.process.json')
if(-not $failed -or $r.exit_code -ne 7){throw 'A real native failure was accepted or its code lost'}
$failed=$false
try{Invoke-OwnedProcess $env:CW_FIXTURE_PYTHON ('"'+$child+'" wait') $PSScriptRoot 'timeout' 150|Out-Null}catch{$failed=$true}
$r=Read-JsonFile (Join-Path $PSScriptRoot 'timeout.process.json')
if(-not $failed -or -not $r.timed_out -or (Get-Process -Id $r.process_id -ErrorAction SilentlyContinue)){throw 'Timeout did not stop its own native process'}
''')

    def test_expected_disk_full_during_write_flush_or_dispose_does_not_abort_the_measurement(self):
        self.run_fixture(r'''
. (Join-Path $PSScriptRoot 'Pool.ps1')
Add-Type -TypeDefinition @'
using System;
using System.IO;
public class CapacityFixture:MemoryStream {
    string stage; int code;
    public CapacityFixture(string stage,int code){this.stage=stage;this.code=code;}
    IOException Full(){return new IOException("injected native error",unchecked((int)0x80070000)|code);}
    public override void Write(byte[] b,int offset,int count){if(stage=="write")throw Full();base.Write(b,offset,count);}
    public override void Flush(){if(stage=="flush")throw Full();base.Flush();}
    protected override void Dispose(bool disposing){base.Dispose(disposing);if(stage=="dispose")throw Full();}
}
'@
foreach($stage in @('write','flush','dispose')){
    foreach($code in @(39,112)){
        $r=[DiskWorkload]::FillOwned((New-Object CapacityFixture($stage,$code)),4096,$true,(New-Object byte[] 4096))
        if($r -ne $code){throw ('Lost full-disk result at '+$stage)}
    }
    $failed=$false
    try{[DiskWorkload]::FillOwned((New-Object CapacityFixture($stage,5)),4096,$true,(New-Object byte[] 4096))|Out-Null}catch{$failed=$true}
    if(-not $failed){throw ('An unrelated IO error became disk-full at '+$stage)}
}
''')

    def test_storage_visibility_can_lag_after_successful_diskpart_attach(self):
        self.run_fixture(r'''
. (Join-Path $PSScriptRoot 'Pool.ps1')
$script:polls=0
function Start-Sleep{}
function Get-DiskImage { [CmdletBinding()]param([string]$ImagePath)
    $script:polls++
    if($script:polls -eq 1){throw 'Storage not refreshed yet'}
    return [pscustomobject]@{Attached=($script:polls -ge 3)}
}
function Get-Disk { [CmdletBinding()]param([Parameter(ValueFromPipeline=$true)]$InputObject) process{return [pscustomobject]@{Number=17;IsBoot=$false;IsSystem=$false;Size=1280MB}} }
$disk=Wait-PoolDisk @{image='fixture.vhd'} 1
if($disk.Number -ne 17 -or $script:polls -ne 3){throw 'Storage was inspected before the owned VHD became visible'}
''')

    def test_removed_owned_pool_is_idempotent_but_foreign_manifest_is_rejected(self):
        self.run_fixture(r'''
. (Join-Path $PSScriptRoot 'Pool.ps1')
$env:LOCALAPPDATA=Join-Path $PSScriptRoot 'local'
$env:SystemDrive='C:'
$base=Join-Path $env:LOCALAPPDATA 'Coursework/DiskCapacity/runs/20261205_120000_deadbeef'
New-Item -ItemType Directory -Path $base -Force|Out-Null
$pool=@{id='20261205_120000_deadbeef';base=$base;image=(Join-Path $base 'pool.vhd');root='Z:\';label='cwDdeadbeef'}
Write-JsonFile (Join-Path $base 'pool-owner.json') $pool
function Get-DiskImage{throw 'Missing images must not be inspected or detached'}
foreach($n in 1..2){$r=Close-DiskPool $pool;if(-not $r.verified -or -not $r.vhd_removed -or -not $r.already_absent){throw 'Cleanup is not idempotent'}}
$pool.image=Join-Path $PSScriptRoot 'unowned.vhd'
$failed=$false
try{Close-DiskPool $pool|Out-Null}catch{$failed=$true}
if(-not $failed){throw 'An unowned path passed cleanup'}
''')

    def test_old_or_running_controller_session_is_rejected_before_disk_creation(self):
        self.run_fixture(r'''
. (Join-Path $PSScriptRoot 'Pool.ps1')
$errors=$null;$tokens=$null
$ast=[Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot 'Run-Disk.ps1'),[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'PowerShell syntax errors'}
$definitions=@($ast.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst]},$false))
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'Functions.ps1'),(($definitions|ForEach-Object{$_.Extent.Text})-join "`n"))
. (Join-Path $PSScriptRoot 'Functions.ps1')
$script:Connection=@{id='20261205_120000_deadbeef'}
$good=@{session_id=$script:Connection.id;protocol='cw-disk-capacity-v1';client_revision=5;state='waiting'}
Assert-CurrentClient $good
foreach($field in @('session_id','protocol','client_revision','state')){
    $bad=$good.Clone();$bad[$field]='stale'
    $failed=$false
    try{Assert-CurrentClient $bad}catch{$failed=$true}
    if(-not $failed){throw ('Old connection was accepted: '+$field)}
}
''')

    def test_windows_client_collects_and_uploads_diagnostics_after_an_early_diskpart_failure(self):
        self.run_fixture(r'''
. (Join-Path $PSScriptRoot 'Pool.ps1')
$errors=$null;$tokens=$null
$ast=[Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot 'Run-Disk.ps1'),[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'PowerShell syntax errors'}
$definitions=@($ast.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst]},$false))
$text=($definitions|ForEach-Object{$_.Extent.Text})-join "`n"
$text=$text.Replace("[Environment]::GetFolderPath('Desktop')",'$PSScriptRoot')
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'Functions.ps1'),$text)
. (Join-Path $PSScriptRoot 'Functions.ps1')
$env:LOCALAPPDATA=Join-Path $PSScriptRoot 'local'
$Cleanup=$false
$ConnectionPath=Join-Path $PSScriptRoot 'connection.json'
$identity='20261205_120000_deadbeef'
Write-JsonFile $ConnectionPath @{api='http://192.168.64.1:8120';token=('a'*48);id=$identity;protocol='cw-disk-capacity-v1';client_revision=5}
$script:stages=@();$script:closed=$false;$script:uploaded=$false
function Get-Command{}
function Find-Code{return (Join-Path $PSScriptRoot 'Code.exe')}
function Repair-OwnedPools{}
function New-DiskPool([string]$Identity){
    $base=Join-Path $env:LOCALAPPDATA ('Coursework/DiskCapacity/runs/'+$Identity)
    New-Item -ItemType Directory -Path $base -Force|Out-Null
    Write-JsonFile (Join-Path $base 'pool-owner.json') @{id=$Identity;base=$base;image=(Join-Path $base 'pool.vhd')}
    [IO.File]::WriteAllText((Join-Path $base 'create.stdout.txt'),'fixture native output')
    Write-JsonFile (Join-Path $base 'create.process.json') @{exit_code=7}
    throw 'Fixture native failure at create'
}
function Stop-ActiveEditor{return @{verified=$true}}
function Close-DiskPool($Pool){$script:closed=$true;return @{verified=$true;vhd_removed=$true}}
function Api([string]$Path,$Value=$null){
    $script:stages+=$Path
    if($Path -eq '/client/phase'){return @{session_id=$identity;protocol='cw-disk-capacity-v1';client_revision=5;state='waiting'}}
    if($Path -eq '/client/finished'){
        if(-not $Value.cleanup.verified -or -not $Value.diagnostics_uploaded -or -not $script:uploaded){throw 'Final receipt preceded cleanup or diagnostic upload'}
    }
    return @{saved=$true}
}
function Send-Diagnostics([string]$Zip){
    if(-not $script:closed){throw 'Diagnostics were uploaded before cleanup'}
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zipfile=[IO.Compression.ZipFile]::OpenRead($Zip)
    try{
        $names=@($zipfile.Entries|ForEach-Object{$_.FullName})
        foreach($name in @('cleanup.json','client_error.json','create.stdout.txt','create.process.json')){if($names -notcontains $name){throw ('Missing diagnostics: '+$name)}}
        $entry=$zipfile.GetEntry('client_error.json');$reader=New-Object IO.StreamReader($entry.Open())
        try{$e=$reader.ReadToEnd()|ConvertFrom-Json}finally{$reader.Dispose()}
        if($e.error -notlike '*Fixture native failure*' -or -not $e.detail.script_stack){throw 'Original error or stack was lost'}
    }finally{$zipfile.Dispose()}
    $script:uploaded=$true
    return @{saved=$true}
}
Invoke-DiskExperiment
if(-not $script:closed -or -not $script:uploaded -or ($script:stages -join ',') -ne '/client/phase,/client/error,/client/finished'){throw 'Early failure flow did not finish in the expected order'}
''')

    def test_writer_uses_real_bytes_and_refuses_to_overwrite_an_existing_nonempty_file(self):
        self.run_fixture(r'''
. (Join-Path $PSScriptRoot 'Pool.ps1')
$file=Join-Path $PSScriptRoot 'fixture-only.bin'
[IO.File]::WriteAllBytes($file,[byte[]]@())
$r=[DiskWorkload]::Write($file,16MB,$false)
if($r[0] -ne 16MB -or $r[1] -ne 0){throw 'Real fixture write failed'}
$hash=(Get-FileHash -LiteralPath $file).Hash
$rejected=$false
try{[DiskWorkload]::Write($file,16MB,$false)|Out-Null}catch{$rejected=$true}
if(-not $rejected -or (Get-FileHash -LiteralPath $file).Hash -ne $hash){throw 'Existing data was overwritten'}
''')

    def test_pool_format_and_detach_stop_when_selected_disk_is_marked_as_boot(self):
        self.run_fixture(r'''
. (Join-Path $PSScriptRoot 'Pool.ps1')
$env:LOCALAPPDATA=Join-Path $PSScriptRoot 'local'
$env:SystemDrive='C:'
function Get-SystemFreeBytes{return 10GB}
$script:calls=@()
function Invoke-DiskPart([string[]]$Commands,[string]$Base,[string]$Name){
    $script:calls+=,$Commands
    if($Name -ne 'create'){throw 'Formatting or detaching was attempted on the boot fixture'}
    if($Commands.Count -ne 3 -or $Commands[0] -notmatch '^create vdisk file="([^"]+)" maximum=1280 type=fixed$' -or $Commands[2] -ne 'attach vdisk'){throw 'Invalid bounded VHD creation commands'}
    $file=$Matches[1]
    $stream=[IO.File]::Open($file,[IO.FileMode]::CreateNew)
    try{$stream.SetLength(1280MB+512)}finally{$stream.Dispose()}
}
function Get-DiskImage { [CmdletBinding()]param([string]$ImagePath) return [pscustomobject]@{Attached=$true} }
function Get-Disk { [CmdletBinding()]param([Parameter(ValueFromPipeline=$true)]$InputObject) process{return [pscustomobject]@{IsBoot=$true;IsSystem=$false;Size=1280MB;PartitionStyle='RAW'}} }
$rejected=$false
try{New-DiskPool '20261205_120000_deadbeef'|Out-Null}catch{if($_.Exception.Message -like '*Refusing to format*'){$rejected=$true}else{throw}}
if(-not $rejected -or $script:calls.Count -ne 1){throw 'The boot-disk guard failed'}
$pool=Read-JsonFile (Join-Path $env:LOCALAPPDATA 'Coursework/DiskCapacity/runs/20261205_120000_deadbeef/pool-owner.json')
$rejected=$false
try{Close-DiskPool $pool|Out-Null}catch{if($_.Exception.Message -like '*Refusing to detach*'){$rejected=$true}else{throw}}
if(-not $rejected -or $script:calls.Count -ne 1 -or -not(Test-Path -LiteralPath $pool.image)){throw 'An unrelated disk was detached or deleted'}
''')

    def test_windows_phase_protocol_preserves_all_eight_ids_and_warmup_load_result_cleanup_order(self):
        self.run_fixture(r'''
. (Join-Path $PSScriptRoot 'Pool.ps1')
$errors=$null;$tokens=$null
$ast=[Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot 'Run-Disk.ps1'),[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'PowerShell syntax errors'}
$definitions=@($ast.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst]},$false))
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'Functions.ps1'),(($definitions|ForEach-Object{$_.Extent.Text})-join "`n"))
. (Join-Path $PSScriptRoot 'Functions.ps1')
$script:Code=Join-Path $PSScriptRoot 'Code.exe'
$script:receipts=@();$script:active=$null;$script:loaded=$false
function New-PoolPhase($Pool,[string]$PhaseId){
    $p=Join-Path $Pool.base $PhaseId
    New-Item -ItemType Directory -Path (Join-Path $p 'project')|Out-Null
    return $p
}
function Start-Process {
    $c=Read-JsonFile $env:CW_DISK_CONFIG
    Write-JsonFile (Join-Path $c.evidence 'prepared.json') @{phase_id=$c.phase_id;warmups=2;payload_bytes=262144;editor_version='fixture-only'}
}
function Api([string]$Path,$Value=$null){
    if($Path -eq '/client/phase'){
        $c=Read-JsonFile $env:CW_DISK_CONFIG
        if($script:loaded){
            $rows=@(1..12|ForEach-Object{@{seq=$_;available=$true;status='ok';latency_ms=1;stages_ms=@{verified=$true}}})
            Write-JsonFile (Join-Path $c.evidence 'done.json') @{protocol='cw-disk-capacity-v1';phase_id=$c.phase_id;outcomes=$rows;outstanding_operation=$false}
            return @{state='go';id=$script:active.id;error=''}
        }
        return @{state='fill';id=$script:active.id;operations=@();error=''}
    }
    $stage=($Path -split '/')[2]
    $script:receipts+=($stage+':'+$script:active.id)
    if($stage -eq 'prepared' -and $script:loaded){throw 'Warmups were not before load'}
    if($stage -eq 'loaded'){$script:loaded=$true}
    return @{saved=$true}
}
function Set-DiskLoad($Pool,[string]$PhaseId,$Operations){
    if($script:receipts[-1] -ne ('prepared:'+$PhaseId)){throw 'Load was applied before editor preparation'}
    return @{volume=@{serial='fixture'};images=@()}
}
function Get-PoolInfo($Pool){return @{serial='fixture';free_bytes=1000000000}}
function Stop-ActiveEditor{$script:ActiveProfile=$null;return @{verified=$true}}
function Remove-PoolPhase($Pool,[string]$PhaseId){return @{serial='fixture';free_bytes=1000000000}}
function Start-Sleep{}
$pool=@{base=(Join-Path $PSScriptRoot 'run')}
New-Item -ItemType Directory -Path (Join-Path $pool.base 'export')|Out-Null
for($index=1;$index -le 8;$index++){
    $script:active=@{id=('phase_fixture_'+$index);index=$index;condition='fixture-only'}
    $script:loaded=$false
    Run-Phase $pool $script:active
}
if($script:receipts.Count -ne 32){throw 'Receipt was lost'}
for($index=1;$index -le 8;$index++){
    $expected=@('prepared','loaded','result','cleaned')|ForEach-Object{$_+':phase_fixture_'+$index}
    if(($script:receipts[(4*($index-1))..(4*$index-1)] -join ',') -ne ($expected -join ',')){throw 'Phase order or identity changed'}
}
''')


if __name__=='__main__':unittest.main()
