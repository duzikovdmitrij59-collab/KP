import copy
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import manager_disk as manager
import remote_disk as remote
from protocol import LIMIT,RESOURCE

SWARM=Path(os.environ.get('CW_SWARM_SOURCE',str(ROOT.parents[1]/'swarm')))
sys.path.insert(0,str(SWARM))
try:
    from fastapi.testclient import TestClient
    sr=importlib.import_module('pattern.sr')
    common=importlib.import_module('pattern.common')
except ImportError:
    sr=None


class LedgerFixture:
    def __init__(self):
        zero={key:0 for key in RESOURCE}
        limits={**LIMIT,'disk_bytes':40*1024**3,'ram_mib':1536,'cpu_mcpu':3000}
        self.data={'config':{'mode':'protected','paused':False,'blocked':False,'rate_limit':50},
            'budgets':[{'scope':scope,'limits':copy.deepcopy(limits),'reserved':dict(zero),'allocated':dict(zero)}for scope in('server','project:coursework')],
            'requests':[],'events':[]}
        self.resets=[]

    def reset_lab(self,case):
        self.resets.append(case.mode)
        for budget in self.data['budgets']:
            budget['limits']=(case.project_limit if budget['scope']!='server'and case.project_limit is not None else case.limit).model_dump()
            budget['reserved']={key:0 for key in RESOURCE};budget['allocated']={key:0 for key in RESOURCE}
        self.data['config'].update(mode=case.mode,paused=case.paused,rate_limit=case.rate_limit)
        self.data['requests']=[];self.data['events']=[]

    def snapshot(self):return copy.deepcopy(self.data)

    def connect(self):
        ledger=self
        class Connection:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def execute(self,query,params=None):
                if query=='UPDATE lab_config SET paused=%s':ledger.data['config']['paused']=params[0]
                elif query!='SELECT 1':raise AssertionError('Unexpected fixture SQL: '+query)
        return Connection()


@unittest.skipUnless(sr is not None,'The original Swarm SR source and its test dependencies are needed')
class ManagerTests(unittest.TestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory();self.addCleanup(directory.cleanup)
        self.root=Path(directory.name);self.ledger=LedgerFixture();self.original_ledger=self.ledger.snapshot()
        self.spec={'Name':'pattern_sr','TaskTemplate':{'ContainerSpec':{'Image':'vm-pattern:swarm34@sha256:fixture',
            'Env':['LAB_MODE=true','API_BACKEND=model','ALLOW_UNSAFE_BASELINE=false','UNCHANGED=keep'],
            'Secrets':[{'SecretID':'fixture-reference'}]},'Resources':{'Limits':{'NanoCPUs':500000000}}},
            'Mode':{'Replicated':{'Replicas':2}},'Labels':{'fixture':'keep'}}
        self.original_spec=copy.deepcopy(self.spec);self.commands=[];self.fail_update=False;self.stale_replica=False
        for target,name,value in[(manager,'RESULTS',self.root),(manager,'SAVED',self.root/'original_sr_service.json'),
                (remote,'ROOT',self.root),(sr,'ledger',self.ledger),
                (sr,'setting',lambda key,default=None:manager.environment(self.spec).get(key,default)),
                (common,'setting',lambda key,default=None:'a'*32 if key=='ADMIN_KEY'else manager.environment(self.spec).get(key,default))]:
            p=patch.object(target,name,value);p.start();self.addCleanup(p.stop)
        client=TestClient(sr.app);self.addCleanup(client.close);self.client=client
        for target,name,value in[(manager,'docker',self.docker),(remote,'request',self.request),
                (remote.socket,'getaddrinfo',lambda *args,**kwargs:[(2,1,6,'',('10.0.1.1',8000)),(2,1,6,'',('10.0.1.2',8000))])]:
            p=patch.object(target,name,value);p.start();self.addCleanup(p.stop)

    def request(self,base,path,body=None,key='admin'):
        if base==remote.SD:raise AssertionError('Preflight or cleanup submitted a VM request')
        if self.stale_replica and base=='http://10.0.1.2:8000'and body and body.get('mode')=='count_only':
            return 403,{'detail':'unsafe_baseline_disabled'}
        headers={'Authorization':'Bearer '+'a'*32}
        response=self.client.get(path,headers=headers)if body is None else self.client.post(path,json=body,headers=headers)
        return response.status_code,response.json()

    def docker(self,*args,capture=False):
        self.commands.append(args)
        if args[:2]==('service','inspect'):return json.dumps([{'Spec':self.spec}])
        if args[:2]==('service','update'):
            self.assertIn('--no-resolve-image',args);self.assertEqual(args[-1],'pattern_sr')
            env=manager.environment(self.spec)
            if '--env-add'in args:
                name,value=args[args.index('--env-add')+1].split('=',1);self.assertEqual(name,manager.FLAG);env[name]=value
                if value=='true':self.assertTrue(self.ledger.data['config']['paused'],'SV must be paused before enabling the comparison flag')
            elif '--env-rm'in args:
                name=args[args.index('--env-rm')+1];self.assertEqual(name,manager.FLAG);env.pop(name,None)
            else:raise AssertionError('Unexpected service mutation')
            self.spec['TaskTemplate']['ContainerSpec']['Env']=[name+'='+value for name,value in env.items()]
            if self.fail_update:self.fail_update=False;raise RuntimeError('Fixture interruption after applying the environment change')
            return
        if args[:1]==('run',):
            count=next(arg.split('=',1)[1]for arg in args if arg.startswith('EXPECTED_SR_REPLICAS='))
            with patch.dict(os.environ,{'EXPECTED_SR_REPLICAS':count}):remote.main(args[-2],args[-1])
            return
        raise AssertionError('Unexpected Docker command: '+str(args))

    def test_real_sr_api_denies_baseline_until_setup_then_all_replicas_and_restore_pass(self):
        code,data=self.request(remote.SR,'/lab/reset',{'limit':LIMIT,'mode':'count_only','paused':True,'rate_limit':1000})
        self.assertEqual((code,data),(403,{'detail':'unsafe_baseline_disabled'}))
        manager.setup('test_12345')
        self.assertEqual(manager.environment(self.spec)[manager.FLAG],'true')
        preflight=json.loads((self.root/'preflight.json').read_text())
        self.assertTrue(preflight['verified']);self.assertEqual(preflight['requests_submitted'],0)
        self.assertEqual([(r['mode'],r['replica'])for r in preflight['checks']],
            [(mode,address)for mode in('count_only','protected')for address in('10.0.1.1','10.0.1.2')])
        self.assertEqual(self.ledger.resets,['count_only','count_only','protected','protected'])
        manager.restore('test_12345')
        self.assertEqual(manager.normalized(self.spec),manager.normalized(self.original_spec))
        self.assertEqual(self.ledger.snapshot(),self.original_ledger)
        self.assertFalse(manager.SAVED.exists())
        self.assertTrue(json.loads((self.root/'service_restored.json').read_text())['verified'])

    def test_one_stale_replica_stops_preflight_and_cleanup_restores_the_original_flag(self):
        self.stale_replica=True
        with self.assertRaisesRegex(RuntimeError,'preflight failed'):manager.setup('test_12345')
        self.assertTrue(manager.SAVED.exists());self.assertFalse((self.root/'preflight.json').exists())
        self.assertFalse(self.ledger.data['requests'])
        manager.restore('test_12345')
        self.assertEqual(manager.environment(self.spec)[manager.FLAG],'false')
        self.assertEqual(self.ledger.snapshot(),self.original_ledger)

    def test_interrupted_service_update_is_recoverable(self):
        self.fail_update=True
        with self.assertRaisesRegex(RuntimeError,'Fixture interruption'):manager.setup('test_12345')
        self.assertTrue(manager.SAVED.exists());self.assertEqual(manager.environment(self.spec)[manager.FLAG],'true')
        manager.restore('test_12345')
        self.assertEqual(manager.normalized(self.spec),manager.normalized(self.original_spec))
        self.assertFalse(manager.SAVED.exists())

    def test_pending_execution_is_preserved_and_comparison_flag_is_still_restored(self):
        manager.setup('test_12345');self.ledger.data['requests']=[{'state':'executing'}]
        resets=len(self.ledger.resets)
        with self.assertRaisesRegex(RuntimeError,'ledger needs inspection'):manager.restore('test_12345')
        self.assertEqual(manager.environment(self.spec)[manager.FLAG],'false')
        self.assertEqual(len(self.ledger.resets),resets)
        self.assertEqual(self.ledger.data['requests'],[{'state':'executing'}])
        self.assertTrue(manager.SAVED.exists());self.assertTrue((self.root/'original.json').exists())

    def test_foreign_owner_cannot_restore_an_active_experiment(self):
        manager.setup('test_12345');commands=len(self.commands)
        with self.assertRaisesRegex(RuntimeError,'Another disk experiment'):manager.restore('other_12345')
        self.assertEqual(len(self.commands),commands)
        manager.restore('test_12345')

    def test_unrelated_environment_and_absent_or_pre_enabled_flags_are_preserved(self):
        for original in(None,'true'):
            env=manager.environment(self.original_spec)
            if original is None:env.pop(manager.FLAG)
            else:env[manager.FLAG]=original
            self.spec=copy.deepcopy(self.original_spec)
            self.spec['TaskTemplate']['ContainerSpec']['Env']=[key+'='+value for key,value in env.items()]
            before=copy.deepcopy(self.spec)
            manager.setup('test_12345');manager.restore('test_12345')
            self.assertEqual(manager.normalized(self.spec),manager.normalized(before))

    def test_production_or_non_model_service_is_rejected_without_changes(self):
        for name,value in(('LAB_MODE','false'),('API_BACKEND','utm')):
            self.spec=copy.deepcopy(self.original_spec);env=manager.environment(self.spec);env[name]=value
            self.spec['TaskTemplate']['ContainerSpec']['Env']=[key+'='+v for key,v in env.items()]
            with self.assertRaisesRegex(RuntimeError,'requires the existing model laboratory'):manager.setup('test_12345')
            self.assertFalse(manager.SAVED.exists());self.assertFalse((self.root/'original.json').exists())
            self.assertFalse(any(args[:2]==('service','update')for args in self.commands))

    def test_used_ledger_capture_failure_is_cleaned_without_resetting_foreign_requests(self):
        self.ledger.data['requests']=[{'state':'completed'}]
        before=self.ledger.snapshot()
        with self.assertRaisesRegex(RuntimeError,'ledger is not empty'):manager.setup('test_12345')
        self.assertTrue(manager.SAVED.exists())
        manager.restore('test_12345')
        self.assertEqual(self.ledger.snapshot(),before)
        self.assertFalse(manager.SAVED.exists())
        receipt=json.loads((self.root/'service_restored.json').read_text())
        self.assertTrue(receipt['ledger_not_captured'])


if __name__=='__main__':unittest.main()
