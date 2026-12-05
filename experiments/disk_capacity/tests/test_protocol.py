import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import protocol as p
import remote_disk as remote


def volume(free=200*p.MIB):
    return {'filesystem':'NTFS','total_bytes':1278*p.MIB,'free_bytes':free,
            'serial':'unique-data-volume','is_boot':False,'is_system':False,'system_drive':False}


def admission(mode):
    count=2 if mode=='without_pattern'else 1
    ids=[str(uuid4())for _ in range(count)]
    requests=[{'http_status':202,'response':{'operation_id':op}}for op in ids]
    if count==1:requests.append({'http_status':409,'response':{'reason':'quota_exceeded'}})
    budgets=[{'scope':scope,'limits':copy.deepcopy(p.LIMIT),'allocated':{k:0 for k in p.RESOURCE},
              'reserved':{k:v*count for k,v in p.RESOURCE.items()}}for scope in('server','project:coursework')]
    return {'requests':requests,'snapshot':{'config':{'mode':'count_only'if count==2 else'protected','paused':True},
            'budgets':budgets,'requests':[{'state':'admitted'}for _ in ids]}},ids


def load(mode,ids):
    images=[]
    for i,op in enumerate(ids):
        size=p.GIB if i==0 else 200*p.MIB
        images.append({'operation_id':op,'requested_bytes':p.GIB,'bytes_written':size,'length_bytes':size,
                       'allocated_bytes':size,'win32_error':0 if i==0 else 112,'sparse':False,'compressed':False})
    full=mode=='without_pattern'
    return {'volume':volume(0 if full else 200*p.MIB),'images':images,
            'oracle':{'success':not full,'win32_error':112 if full else 0}}


def measurement(identity,success):
    rows=[]
    for n in range(1,13):
        rows.append({'seq':n,'available':success,'status':'ok'if success else'operation_error',
                     'latency_ms':300,'stages_ms':{'verified':True}if success else None})
    return {'phase_id':identity,'protocol':p.PROTOCOL,'prepared':{'warmups':2,'payload_bytes':p.PAYLOAD},
            'editor_cleanup':{'verified':True},'outcomes':rows,'outstanding_operation':False}


class ProtocolTests(unittest.TestCase):
    def test_schedule_is_fixed_and_alternated(self):
        q=p.plan('protected');self.assertEqual(len(q['phases']),8)
        self.assertEqual([r['condition']for r in q['phases'][1:7]],['protected','without_pattern','without_pattern','protected','protected','without_pattern'])
        self.assertEqual(q['phases'][-1]['kind'],'recovery')

    def test_count_is_not_the_binding_quota(self):
        self.assertLessEqual(2*p.RESOURCE['vm_count'],p.LIMIT['vm_count'])
        self.assertGreater(2*p.RESOURCE['disk_bytes'],p.LIMIT['disk_bytes'])
        self.assertLessEqual(2*p.RESOURCE['cpu_mcpu'],p.LIMIT['cpu_mcpu'])
        self.assertLessEqual(2*p.RESOURCE['ram_mib'],p.LIMIT['ram_mib'])

    def test_real_admission_reservations(self):
        for mode in('without_pattern','protected'):
            a,ids=admission(mode);self.assertEqual(p.validate_admission(a,mode),ids)
            a['snapshot']['budgets'][0]['allocated']['vm_count']=1
            with self.assertRaises(ValueError):p.validate_admission(a,mode)

    def test_rate_limit_is_not_a_quota_refusal(self):
        a,_=admission('protected');a['requests'][1]={'http_status':429,'response':{}}
        with self.assertRaises(ValueError):p.validate_admission(a,'protected')

    def test_volume_cannot_be_system_or_sparse(self):
        v=volume();v['is_system']=True
        with self.assertRaises(ValueError):p.validate_volume(v)
        ids=[str(uuid4())];r=load('protected',ids);r['images'][0]['sparse']=True
        with self.assertRaises(ValueError):p.validate_load(r,{'condition':'protected'},ids,volume())

    def test_capacity_full_requires_native_error_and_oracle(self):
        ids=[str(uuid4()),str(uuid4())];r=load('without_pattern',ids)
        p.validate_load(r,{'condition':'without_pattern'},ids,volume())
        for code in(5,32,28,0):
            bad=copy.deepcopy(r);bad['images'][1]['win32_error']=code
            with self.assertRaises(ValueError):p.validate_load(bad,{'condition':'without_pattern'},ids,volume())
        r['oracle']['success']=True
        with self.assertRaises(ValueError):p.validate_load(r,{'condition':'without_pattern'},ids,volume())

    def test_another_volume_or_operation_is_rejected(self):
        ids=[str(uuid4())];r=load('protected',ids)
        p.validate_load(r,{'condition':'protected'},ids,volume())
        r['volume']['serial']='other'
        with self.assertRaises(ValueError):p.validate_load(r,{'condition':'protected'},ids,volume())

    def test_all_failures_are_valid_measurements(self):
        m=measurement('phase_1234',False)
        result=p.summarize_measurement(m,{'id':'phase_1234'})
        self.assertEqual(result['within_2s'],0);self.assertIsNone(result['p95_ms'])
        self.assertEqual(result['planned'],12)

    def test_all_success_is_allowed_in_either_mode(self):
        m=measurement('phase_1234',True)
        self.assertEqual(p.summarize_measurement(m,{'id':'phase_1234'})['within_2s'],12)

    def test_duplicate_or_unverified_outcome_is_invalid(self):
        m=measurement('phase_1234',True);m['outcomes'][1]['seq']=1
        with self.assertRaises(ValueError):p.summarize_measurement(m,{'id':'phase_1234'})
        m=measurement('phase_1234',True);m['outcomes'][0]['stages_ms']['verified']=False
        with self.assertRaises(ValueError):p.summarize_measurement(m,{'id':'phase_1234'})

    def test_unclosed_editor_is_not_counted(self):
        m=measurement('phase_1234',True);m['editor_cleanup']['verified']=False
        with self.assertRaises(ValueError):p.summarize_measurement(m,{'id':'phase_1234'})


class RestorationTests(unittest.TestCase):
    def test_capture_does_not_reset_a_used_ledger(self):
        with tempfile.TemporaryDirectory()as d,patch.object(remote,'ROOT',Path(d)):
            snap={'config':{'mode':'protected','blocked':False},'requests':[{'state':'completed'}], 'budgets':[]}
            with patch.object(remote,'call',return_value=snap)as c:
                with self.assertRaises(RuntimeError):remote.main('capture','test_12345')
                self.assertEqual(c.call_count,1)
                self.assertFalse((Path(d)/'original.json').exists())

    def test_restore_cannot_discard_execution_or_someone_elses_snapshot(self):
        with tempfile.TemporaryDirectory()as d,patch.object(remote,'ROOT',Path(d)):
            (Path(d)/'original.json').write_text(json.dumps({'id':'test_12345','snapshot':{}}))
            with patch.object(remote,'call')as c:
                with self.assertRaises(RuntimeError):remote.main('restore','test_other')
                c.assert_not_called()
            with patch.object(remote,'call',return_value={'budgets':[],'requests':[{'state':'executing'}]})as c:
                with self.assertRaises(RuntimeError):remote.main('restore','test_12345')
                self.assertEqual(c.call_count,1)


if __name__=='__main__':unittest.main()
