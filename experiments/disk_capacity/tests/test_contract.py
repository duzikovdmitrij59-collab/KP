import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import protocol

PWSH=os.environ.get('CW_TEST_PWSH')or shutil.which('pwsh')
NODE=os.environ.get('CODEX_PRIMARY_RUNTIME_NODE')or shutil.which('node')


@unittest.skipUnless(PWSH and NODE,'PowerShell and Node are needed for the real serialized contract test')
class ContractTests(unittest.TestCase):
    def test_real_scheduler_json_is_read_by_powershell_and_rechecked_by_python(self):
        with tempfile.TemporaryDirectory()as d:
            folder=Path(d)
            r=subprocess.run([NODE,str(ROOT/'tests/generate_contract.js'),d],capture_output=True,text=True,timeout=10)
            self.assertEqual(r.returncode,0,r.stdout+r.stderr)
            for mode in ('success','error','pending'):
                result=json.loads((folder/mode/'done.json').read_text())
                self.assertIs(type(result['outstanding_operation']),bool)
                self.assertEqual(result['outstanding_operation'],mode=='pending')
                measured={**result,'prepared':{'warmups':2,'payload_bytes':protocol.PAYLOAD},'editor_cleanup':{'verified':True}}
                summary=protocol.summarize_measurement(measured,{'id':'contract_'+mode})
                self.assertEqual(summary['within_2s'],12 if mode=='success'else 0)
                self.assertEqual(summary['planned'],12)
            good=json.loads((folder/'success/done.json').read_text())
            missing={k:v for k,v in good.items()if k!='outstanding_operation'}
            string_flag={**good,'outstanding_operation':'false'}
            (folder/'missing.json').write_text(json.dumps(missing))
            (folder/'string_flag.json').write_text(json.dumps(string_flag))
            for invalid in(missing,string_flag):
                with self.assertRaisesRegex(ValueError,'pending-operation flag'):
                    protocol.summarize_measurement({**invalid,'prepared':{'warmups':2,'payload_bytes':protocol.PAYLOAD},'editor_cleanup':{'verified':True}},{'id':'contract_success'})
            shutil.copyfile(ROOT/'windows/Pool.ps1',folder/'Pool.ps1')
            shutil.copyfile(ROOT/'windows/Run-Disk.ps1',folder/'Run-Disk.ps1')
            (folder/'read.ps1').write_text(r'''
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'Pool.ps1')
$errors=$null;$tokens=$null
$ast=[Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot 'Run-Disk.ps1'),[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'PowerShell syntax errors'}
$definition=$ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Read-DiskCompletion'},$true)
Invoke-Expression $definition.Extent.Text
foreach($mode in @('success','error','pending')) {
    $result=Read-DiskCompletion (Join-Path $PSScriptRoot ($mode+'/done.json')) ('contract_'+$mode)
    if($result.outstanding_operation -isnot [bool] -or $result.outstanding_operation -ne ($mode -eq 'pending')){throw 'The pending-operation flag was changed by PowerShell'}
    if(@($result.outcomes).Count -ne 12){throw 'PowerShell lost scheduled outcomes'}
}
foreach($name in @('missing','string_flag')) {
    $failed=$false
    try {Read-DiskCompletion (Join-Path $PSScriptRoot ($name+'.json')) 'contract_success'|Out-Null}
    catch {if($_.Exception -is [Management.Automation.PropertyNotFoundException]){throw 'An unguarded property read remains'};$failed=$true}
    if(-not $failed){throw ('Invalid JSON was accepted: '+$name)}
}
''')
            r=subprocess.run([PWSH,'-NoLogo','-NoProfile','-File',str(folder/'read.ps1')],capture_output=True,text=True,timeout=15)
            self.assertEqual(r.returncode,0,r.stdout+r.stderr)


if __name__=='__main__':unittest.main()
