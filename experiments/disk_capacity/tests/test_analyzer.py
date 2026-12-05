import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import protocol as p
from analyze_disk import analyze_folder
from test_protocol import volume, admission, load, measurement


def build_fixture(root):
    identity='20261205_120000_deadbeef'
    write=lambda name,value:(root/name).write_text(json.dumps(value))
    schedule=p.plan('protected')
    v=volume(1200*p.MIB)
    old={'budgets':[],'config':{'mode':'protected','paused':False},'requests':[]}
    write('sr_original.json',{'id':identity,'snapshot':old});write('sr_restored.json',old)
    write('plan.json',schedule);write('windows_system.json',{'pool':v})
    write('windows_finished.json',{'cleanup':{'verified':True,'vhd_removed':True},'error':None})
    report={'protocol':p.PROTOCOL,'id':identity,'plan':schedule,'plan_sha256':p.digest(schedule),
            'cleanup_complete':True,'phases':[]}
    for step in schedule['phases']:
        phase_id=step['key']+'_'+identity
        if step['kind']=='comparison':
            a,ops=admission(step['condition'])
        else:
            a={'requests':[],'snapshot':{'budgets':[]}};ops=[]
        receipt=load(step['condition'],ops)
        m=measurement(phase_id,step['condition']!='without_pattern')
        m['prepared']['editor_version']='fixture-only-not-native'
        m['load']=receipt;m['volume_at_end']=receipt['volume']
        write('sr_'+phase_id+'.json',a);write(phase_id+'_loaded.json',receipt)
        write(phase_id+'_prepared.json',m['prepared']);write(phase_id+'_result.json',m)
        write(phase_id+'_cleaned.json',{'verified':True,'volume':v})
        metrics=p.summarize_measurement(m,{'id':phase_id})
        report['phases'].append({**step,'id':phase_id,'admission':a,'load':receipt,'measurement':metrics})
    write('experiment.json',report)
    return report


class AnalyzerTests(unittest.TestCase):
    def test_all_eight_receipts_are_recomputed_and_missing_recovery_cannot_pass(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);report=build_fixture(root)
            result=analyze_folder(root)
            self.assertTrue(result['complete_and_valid']);self.assertEqual(len(result['phases']),8)
            self.assertEqual([r['within_2s']for r in result['phases']],[12,12,0,0,12,12,0,12])
            (root/(report['phases'][-1]['id']+'_result.json')).unlink()
            with self.assertRaises(FileNotFoundError):analyze_folder(root)

    def test_summary_cannot_replace_the_original_outcomes(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);report=build_fixture(root)
            report['phases'][2]['measurement']['within_2s']=12
            (root/'experiment.json').write_text(json.dumps(report))
            with self.assertRaisesRegex(ValueError,'summarized outcomes'):analyze_folder(root)

    def test_unremoved_vhd_invalidates_the_complete_series(self):
        with tempfile.TemporaryDirectory()as d:
            root=Path(d);build_fixture(root)
            (root/'windows_finished.json').write_text(json.dumps({'cleanup':{'verified':True,'vhd_removed':False},'error':None}))
            with self.assertRaisesRegex(ValueError,'Cleanup'):analyze_folder(root)


if __name__=='__main__':unittest.main()
