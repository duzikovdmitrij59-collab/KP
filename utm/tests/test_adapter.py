import copy
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import plistlib
import struct
import sys
import tempfile
import unittest
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import bridge

def message(op=None):
    return {'operation_id':op or str(uuid4()),'params':{'project_id':'coursework',
            'template_id':'base-vm','vcpu_count':1,'cpu_limit_mcpu':1000,
            'ram_mib':512,'disk_max_gib':4},'resource':dict(bridge.RESOURCE)}

class FakeUTM:
    def __init__(self):self.vms={};self.calls=[];self.lose_reply=False;self.wrong_memory=False
    def inspect(self,vm_id,record=None):
        if vm_id==bridge.TEMPLATE:
            return {'id':vm_id,'name':'cw-template','status':'stopped','memory_mib':512,
                    'cpus':1,'disk_mib':4096,'backend':'qemu','accelerated':'true'}
        vm=self.vms[vm_id]
        if record and (vm['name']!=record['name'] or vm['note']!=record['note']):raise RuntimeError('owner mismatch')
        return {k:v for k,v in vm.items() if k!='note'}
    def inventory(self):
        return [{'id':bridge.TEMPLATE,'name':'cw-template','status':'stopped'}]+[
            {k:v[k] for k in ('id','name','status')} for v in self.vms.values()]
    def call(self,action,*args,**kwargs):
        self.calls.append((action,args))
        if action=='clone':
            vm_id=str(uuid4()).upper()
            self.vms[vm_id]={'id':vm_id,'name':args[1],'note':args[2],'status':'stopped',
                'memory_mib':1024 if self.wrong_memory else 512,'cpus':1,
                'disk_mib':4096,'backend':'qemu','accelerated':'true'}
            if self.lose_reply:raise TimeoutError('clone acknowledgement lost')
            return vm_id
        if action=='find':
            for v in self.vms.values():
                if v['name']==args[0]:
                    if v['note']!=args[1]:raise RuntimeError('owner mismatch')
                    return v['id']
            return 'ABSENT'
        vm_id,name,note=args
        row={'name':name,'note':note}
        actual=self.inspect(vm_id,row)
        if action=='inspect-owned':return '\t'.join(str(actual[k]) for k in ('id','name','status','memory_mib','cpus','backend','accelerated'))
        if action=='start':self.vms[vm_id]['status']='started';return 'started'
        if action=='stop':self.vms[vm_id]['status']='stopped';return 'stopped'
        if action=='delete':del self.vms[vm_id];return 'DELETED'
        raise AssertionError(action)

class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.utm=FakeUTM();self.adapter=bridge.Adapter(self.temp.name,self.utm);self.adapter.ready()
    def admitted(self):
        body=message();self.adapter.submit(body,background=False)
        self.adapter.create(body['operation_id'])
        return body
    def test_simultaneous_retries_do_not_clone_twice(self):
        body=message()
        with ThreadPoolExecutor(12) as pool:list(pool.map(lambda _:self.adapter.submit(body,background=False),range(12)))
        self.adapter.create(body['operation_id'])
        self.assertEqual(sum(a=='clone' for a,_ in self.utm.calls),1)
        self.assertTrue(self.adapter.lookup(body['operation_id'])['object']['running'])
    def test_changed_request_reusing_operation_is_rejected(self):
        body=message();self.adapter.submit(body,background=False)
        changed=copy.deepcopy(body);changed['params']['ram_mib']=1024
        with self.assertRaises(ValueError):self.adapter.submit(changed,background=False)
        self.assertFalse(any(a=='clone' for a,_ in self.utm.calls))
    def test_second_operation_hits_physical_fail_safe(self):
        self.adapter.submit(message(),background=False)
        with self.assertRaisesRegex(ValueError,'physical_demo_guard'):
            self.adapter.submit(message(),background=False)
    def test_lost_clone_reply_is_reconciled_without_another_clone(self):
        self.utm.lose_reply=True;body=self.admitted()
        self.assertIsNone(self.adapter.lookup(body['operation_id'])['object'])
        restarted=bridge.Adapter(self.temp.name,self.utm);restarted.ready()
        restarted.refresh();restarted.refresh()
        self.assertTrue(restarted.lookup(body['operation_id'])['object']['running'])
        self.assertEqual(sum(a=='clone' for a,_ in self.utm.calls),1)
    def test_restart_after_planned_record_does_not_send_new_clone(self):
        body=message();self.adapter.submit(body,background=False)
        restarted=bridge.Adapter(self.temp.name,self.utm);restarted.ready();restarted.refresh()
        self.assertIsNone(restarted.lookup(body['operation_id'])['object'])
        self.assertFalse(any(a=='clone' for a,_ in self.utm.calls))
        with self.assertRaises(RuntimeError):restarted.cleanup()
    def test_wrong_actual_memory_never_becomes_completed(self):
        self.utm.wrong_memory=True;body=self.admitted()
        self.assertIsNone(self.adapter.lookup(body['operation_id'])['object'])
        self.assertEqual(self.adapter.records[body['operation_id']]['state'],'uncertain')
        self.adapter.cleanup()  # Wrong config can still be cleaned up if owned.
        self.assertFalse(self.utm.vms)
    def test_cleanup_keeps_unrelated_objects(self):
        self.admitted()
        other=str(uuid4()).upper()
        self.utm.vms[other]={'id':other,'name':'unrelated','note':'not-ours','status':'started'}
        result=self.adapter.cleanup()
        self.assertEqual(len(result['deleted']),1);self.assertEqual(set(self.utm.vms),{other})
    def test_cleanup_refuses_owner_mismatch(self):
        body=self.admitted();row=self.adapter.records[body['operation_id']]
        self.utm.vms[row['vm_id']]['note']='foreign'
        with self.assertRaisesRegex(RuntimeError,'owner mismatch'):self.adapter.cleanup()
        self.assertEqual(sum(a=='delete' for a,_ in self.utm.calls),0)
    def test_protected_uuid_is_not_deleted_even_with_forged_record(self):
        body=message();self.adapter.submit(body,background=False)
        row=self.adapter.records[body['operation_id']];row['state']='uncertain';row['vm_id']=bridge.TEMPLATE
        self.adapter.inflight.clear()
        with self.assertRaisesRegex(RuntimeError,'No confirmed disposable'):self.adapter.cleanup()
        self.assertFalse(any(a in ('stop','delete') for a,_ in self.utm.calls))
    def test_snapshot_does_not_disclose_owner_marker(self):
        self.admitted();text=json.dumps(self.adapter.snapshot())
        self.assertNotIn(self.adapter.owner,text);self.assertNotIn('digest',text)
    def test_boolean_resource_is_not_an_integer(self):
        body=message();body['resource']['vm_count']=True
        with self.assertRaisesRegex(ValueError,'numeric_type'):bridge.validate_request(body)

class DiskTests(unittest.TestCase):
    def test_qcow_capacity_comes_from_header_not_host_allocation(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);(p/'Data').mkdir()
            with (p/'config.plist').open('wb') as f:plistlib.dump({'Drive':[{'ImageType':'Disk','ImageName':'disk.qcow2'},
                {'ImageType':'CD'}]},f)
            header=b'QFI\xfb'+struct.pack('>I',3)+b'\0'*16+struct.pack('>Q',4*1024**3)
            (p/'Data/disk.qcow2').write_bytes(header)
            self.assertEqual(bridge.disk_size_mib(p),4096)
            self.assertEqual((p/'Data/disk.qcow2').stat().st_size,32)
    def test_external_path_is_not_accepted_as_internal_disk(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)
            with (p/'config.plist').open('wb') as f:plistlib.dump({'Drive':[{'ImageType':'Disk','ImageName':'../other'}]},f)
            with self.assertRaisesRegex(RuntimeError,'Invalid internal disk path'):bridge.disk_size_mib(p)

if __name__=='__main__':unittest.main()
