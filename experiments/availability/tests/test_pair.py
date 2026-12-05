import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import Request,build_opener,ProxyHandler
from urllib.error import HTTPError
from uuid import uuid4
import zipfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import utm_base as bridge
from run_pair import Session,verify_inventory,verify_ledger
from analyze_pair import read_measurement,comparison,analyze_folder
from host_metrics import cpu_percent,parse_vm_stat
import run_pair
from console_keys import scan_codes


def message(op=None):
    return {'operation_id':op or str(uuid4()),'params':{'project_id':'coursework',
        'template_id':'base-vm','vcpu_count':1,'cpu_limit_mcpu':1000,
        'ram_mib':512,'disk_max_gib':4},'resource':dict(bridge.RESOURCE)}


class FakeUTM:
    def __init__(self):self.vms={};self.calls=[];self.lose_reply=False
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
                'memory_mib':512,'cpus':1,'disk_mib':4096,'backend':'qemu','accelerated':'true'}
            if self.lose_reply:raise TimeoutError('clone acknowledgement lost')
            return vm_id
        if action=='find':
            for vm in self.vms.values():
                if vm['name']==args[0]:
                    if vm['note']!=args[1]:raise RuntimeError('owner mismatch')
                    return vm['id']
            return 'ABSENT'
        vm_id,name,note=args[:3]
        actual=self.inspect(vm_id,{'name':name,'note':note})
        if action=='inspect-owned':return '\t'.join(str(actual[k]) for k in ('id','name','status','memory_mib','cpus','backend','accelerated'))
        if action=='network':
            if actual['status']!='stopped':raise AssertionError('Network must be set before start')
            if not args[3].startswith('02:'):raise AssertionError('Expected a unique local MAC')
            return 'CONFIGURED'
        if action=='start':self.vms[vm_id]['status']='started';return 'started'
        if action=='stop':self.vms[vm_id]['status']='stopped';return 'stopped'
        if action=='delete':del self.vms[vm_id];return 'DELETED'
        raise AssertionError(action)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.utm=FakeUTM();self.adapter=bridge.Adapter(self.temp.name,self.utm);self.adapter.ready()
    def admitted(self):
        body=message();self.adapter.submit(body,background=False);self.adapter.create(body['operation_id'])
        return body
    def test_limit_is_five_and_not_the_patterns_one_vm_quota(self):
        for _ in range(5):self.admitted()
        with self.assertRaisesRegex(ValueError,'five_vms'):self.adapter.submit(message(),background=False)
        self.assertEqual(len(self.utm.vms),5)
        self.assertEqual(len([v for a,v in self.utm.calls if a=='network']),5)
        self.assertEqual(len({v[3] for a,v in self.utm.calls if a=='network'}),5)
    def test_retry_reuses_operation_without_a_second_clone(self):
        body=self.admitted();self.adapter.submit(body,background=False)
        self.assertEqual(sum(a=='clone' for a,_ in self.utm.calls),1)
    def test_lost_clone_reply_is_reconciled_without_recloning(self):
        self.utm.lose_reply=True;body=self.admitted()
        restarted=bridge.Adapter(self.temp.name,self.utm);restarted.ready();restarted.refresh();restarted.refresh()
        self.assertTrue(restarted.lookup(body['operation_id'])['object']['running'])
        self.assertEqual(sum(a=='clone' for a,_ in self.utm.calls),1)
        self.assertEqual(sum(a=='network' for a,_ in self.utm.calls),1)
    def test_cleanup_refuses_owner_change(self):
        body=self.admitted();row=self.adapter.records[body['operation_id']]
        self.utm.vms[row['vm_id']]['note']='foreign'
        with self.assertRaisesRegex(RuntimeError,'owner mismatch'):self.adapter.cleanup()
        self.assertFalse(any(a=='delete' for a,_ in self.utm.calls))
    def test_cleanup_cannot_delete_an_original_uuid(self):
        body=message();self.adapter.submit(body,background=False)
        self.adapter.records[body['operation_id']]['vm_id']=bridge.TEMPLATE;self.adapter.inflight.clear()
        with self.assertRaisesRegex(RuntimeError,'No confirmed disposable'):self.adapter.cleanup()
        self.assertFalse(any(a in ('stop','delete') for a,_ in self.utm.calls))
    def test_existing_inventory_cannot_be_substituted(self):
        initial=self.utm.inventory();body=self.admitted();vm_id=self.adapter.records[body['operation_id']]['vm_id']
        verify_inventory(self.adapter,initial,[vm_id])
        with self.assertRaisesRegex(RuntimeError,'Число новых'):verify_inventory(self.adapter,initial,[])
    def test_boolean_resources_are_not_accepted(self):
        body=message();body['resource']['vm_count']=True
        with self.assertRaisesRegex(ValueError,'numeric_type'):bridge.validate_request(body)


def fixture_archive(condition='without_pattern',run_id='fixture_0001',failed=0):
    config={'protocol':'vscode-open-edit-save-v2','run_id':run_id,'condition':condition,
        'probes':12,'period_ms':5000,'deadline_ms':2000,'wait_for_go':True}
    ready={**config,'editor_version':'test-fixture-not-a-real-editor'}
    summary={**config,'measurement_valid':True}
    done={'run_id':run_id,'recorded_probes':12}
    rows=[{'seq':n,'status':'timeout' if n<=failed else 'ok','available':n>failed,
           'latency_ms':None if n<=failed else 100} for n in range(1,13)]
    files={'config.json':config,'ready.json':ready,'summary.json':summary,'done.json':done,
           'system.json':{'logical_processors':2,'ram_total_bytes':6*1024**3},
           'prepared.json':{**ready,'warmup_operations':2,'preparation_scope':'before additional VM load'},
           'go.json':{'run_id':run_id,'condition':condition}}
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w') as archive:
        for name,value in files.items():archive.writestr(name,json.dumps(value))
        archive.writestr('events.jsonl','\n'.join(json.dumps(r) for r in rows))
    return out.getvalue()


class EvidenceTests(unittest.TestCase):
    def test_timeouts_are_retained_in_denominator(self):
        value=read_measurement(fixture_archive(failed=4),'without_pattern','fixture_0001')
        self.assertEqual(value['planned'],12);self.assertEqual(value['within_2s'],8)
        self.assertEqual(value['availability_percent'],66.67)
    def test_wrong_run_is_rejected(self):
        with self.assertRaisesRegex(ValueError,'identity'):read_measurement(fixture_archive(),'without_pattern','other_0001')
    def test_unchanged_availability_is_not_declared_a_success(self):
        a=read_measurement(fixture_archive(),'without_pattern','fixture_0001')
        b=read_measurement(fixture_archive('protected'),'protected','fixture_0001')
        self.assertIn('не выявлено',comparison([a,b])['conclusion'])
    def test_worse_availability_is_not_hidden(self):
        a=read_measurement(fixture_archive(),'without_pattern','fixture_0001')
        b=read_measurement(fixture_archive('protected',failed=3),'protected','fixture_0001')
        self.assertLess(comparison([a,b])['availability_difference_pp'],0)
    def test_changed_windows_configuration_invalidates_comparison(self):
        a=read_measurement(fixture_archive(),'without_pattern','fixture_0001');b=copy.deepcopy(a)
        b.update(condition='protected',cpu_count=4)
        with self.assertRaisesRegex(ValueError,'cpu_count'):comparison([a,b])
    def test_archive_path_traversal_is_rejected(self):
        out=io.BytesIO()
        with zipfile.ZipFile(out,'w') as archive:archive.writestr('../config.json','{}')
        with self.assertRaisesRegex(ValueError,'member'):read_measurement(out.getvalue(),'without_pattern','fixture_0001')
    def test_no_conclusion_without_guest_load(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            report={'protected_accounting_valid':True,'phases':[
                {'condition':'without_pattern','load_valid':False},{'condition':'protected'}]}
            (root/'experiment.json').write_text(json.dumps(report))
            with self.assertRaisesRegex(ValueError,'coverage'):analyze_folder(root)
    def test_guest_heartbeats_must_bracket_the_measurement(self):
        with tempfile.TemporaryDirectory() as temp:
            session=Session(None,Path(temp),'fixture_0001','test-only-key')
            op=str(uuid4());session.new_guest(op)
            session.guests[op]['samples']=[{'monotonic':t,'cpu_busy_percent':99} for t in range(9,73,3)]
            self.assertTrue(session.evidence([op],10,70)[0]['load_coverage_valid'])
            session.guests[op]['samples']=session.guests[op]['samples'][:-1]
            self.assertFalse(session.evidence([op],10,70)[0]['load_coverage_valid'])
    def test_guest_hashing_must_be_busy_during_the_measurement(self):
        with tempfile.TemporaryDirectory() as temp:
            session=Session(None,Path(temp),'fixture_0001','test-only-key')
            op=str(uuid4());session.new_guest(op)
            session.guests[op]['samples']=[{'monotonic':t,'cpu_busy_percent':2} for t in range(9,73,3)]
            self.assertFalse(session.evidence([op],10,70)[0]['load_coverage_valid'])
    def test_sr_must_confirm_matching_vm_and_release_reservation(self):
        op=str(uuid4());vm=str(uuid4()).upper()
        snapshot={'requests':[{'id':op,'object_id':vm,'state':'completed'}],
            'budgets':[{'scope':s,'allocated':bridge.RESOURCE,'reserved':{k:0 for k in bridge.RESOURCE}} for s in ['server','project:coursework']]}
        verify_ledger(snapshot,op,vm)
        snapshot['budgets'][0]['reserved']['vm_count']=1
        with self.assertRaisesRegex(RuntimeError,'резерв'):verify_ledger(snapshot,op,vm)
    def test_mac_cpu_uses_interval_ticks_and_the_idle_index(self):
        self.assertEqual(cpu_percent([100,100,100,0],[125,125,150,0]),50)
        self.assertIsNone(cpu_percent([1,1,1,1],[1,1,1,1]))
    def test_free_mac_ram_is_not_mislabeled_available(self):
        value=parse_vm_stat('Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 10.\nPages inactive: 20.\nPages occupied by compressor: 3.\n')
        self.assertEqual(value['free_bytes'],163840)
        self.assertNotIn('available_bytes',value)


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        root=Path(self.temp.name);self.adapter=bridge.Adapter(root/'state',FakeUTM());self.adapter.ready()
        self.session=Session(self.adapter,root,'fixture_0001','fixture-sv-key')
        self.server=run_pair.server_for(self.session,('127.0.0.1',0))
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.server_close);self.addCleanup(self.server.shutdown)
    def call(self,path,token=None,body=None):
        headers={'Authorization':'Bearer '+token} if token else {}
        request=Request('http://127.0.0.1:'+str(self.server.server_port)+path,data=body,headers=headers)
        try:response=build_opener(ProxyHandler({})).open(request,timeout=3)
        except HTTPError as error:response=error
        with response:return response.code,response.read()
    def test_external_network_is_denied_even_with_correct_key(self):
        code,_=self.call('/demo/snapshot','fixture-sv-key')
        self.assertEqual(code,403)
    @patch('run_pair.allowed_peer',return_value=True)
    def test_late_http_create_cannot_run_after_phase_closes(self,_peer):
        payload=json.dumps(message()).encode()
        code,_=self.call('/vms','fixture-sv-key',payload);self.assertEqual(code,409)
        self.assertFalse(self.adapter.records)
        self.session.allow_creation(True)
        code,_=self.call('/vms',self.session.token,payload);self.assertEqual(code,401)
        code,_=self.call('/vms','fixture-sv-key',payload);self.assertEqual(code,202)
        until=time.monotonic()+2
        while self.adapter.inflight and time.monotonic()<until:time.sleep(.01)
        self.session.allow_creation(False)
        code,_=self.call('/vms','fixture-sv-key',json.dumps(message()).encode());self.assertEqual(code,409)
        self.assertEqual(len(self.adapter.records),1)
        self.adapter.cleanup()
    @patch('run_pair.allowed_peer',return_value=True)
    def test_client_download_and_upload_preserve_phase_identity(self,_peer):
        code,data=self.call('/windows/'+self.session.token+'.zip');self.assertEqual(code,200)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            connection=json.loads(archive.read('windows/connection.json'))
            self.assertEqual(connection['token'],self.session.token)
            self.assertIn('windows/Start-Comparison.cmd',archive.namelist())
        self.session.issued_phases['fixture_0001']='without_pattern'
        self.session.phase={'state':'ready','id':'fixture_0001','condition':'without_pattern'}
        code,_=self.call('/client/result/fixture_0001','fixture-sv-key',fixture_archive());self.assertEqual(code,401)
        code,_=self.call('/client/result/fixture_0001',self.session.token,fixture_archive());self.assertEqual(code,200)
        self.assertEqual(self.session.phase['measurement']['within_2s'],12)
        self.assertIsNone(self.session.phase['result_error'])
    @patch('run_pair.allowed_peer',return_value=True)
    def test_short_guest_link_is_authenticated_and_returns_the_bound_script(self,_peer):
        op=str(uuid4());self.session.new_guest(op)
        token=self.session.guests[op]['token']
        code,data=self.call('/b/'+token);self.assertEqual(code,200)
        self.assertIn(op.encode(),data)
        self.assertNotIn(b'__OP__',data)
        self.assertNotIn(b'__TOKEN__',data)
        code,_=self.call('/b/'+'a'*40);self.assertEqual(code,401)
    @patch('run_pair.allowed_peer',return_value=True)
    def test_stage_log_does_not_store_guest_token(self,_peer):
        op=str(uuid4());self.session.new_guest(op)
        token=self.session.guests[op]['token']
        self.call('/b/'+token)
        self.call('/guest/'+token+'/'+op+'/connected')
        text=(self.session.folder/'guest_bootstrap.jsonl').read_text()
        self.assertNotIn(token,text)
        self.assertIn('agent.sh',text);self.assertIn('connected',text)


class CollectionTests(unittest.TestCase):
    @patch('run_pair.download_remote')
    @patch('run_pair.ssh',return_value='["restored_ledger.json"]')
    def test_collection_only_requests_files_that_exist(self,ssh,download):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);run_pair.collect_public_remote(root)
            self.assertEqual(download.call_count,1)
            self.assertEqual(download.call_args.args[0],'restored_ledger.json')
            record=json.loads((root/'collection.json').read_text())
            self.assertEqual(record['collected'],['restored_ledger.json'])
            self.assertEqual(len(record['not_created_or_renamed']),3)
            self.assertFalse(record['transfer_errors'])
    @patch('run_pair.ssh',return_value='["../secrets/sv_key"]')
    @patch('run_pair.download_remote')
    def test_remote_list_cannot_expand_the_evidence_scope(self,download,ssh):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(RuntimeError,'Invalid remote evidence'):run_pair.collect_public_remote(Path(temp))
        download.assert_not_called()


class GuestConnectionTests(unittest.TestCase):
    @patch('run_pair.sleep_until')
    def test_bad_first_console_input_retries_the_same_vm_and_operation(self,_sleep):
        with tempfile.TemporaryDirectory() as temp:
            calls=[];clock=[0.0]
            class Console:
                def call(_self,action,*args,**kwargs):
                    calls.append((action,args))
                    if action=='bootstrap-retry':session.guests[op]['connected']=True
            class Adapter:
                utm=Console()
            session=Session(Adapter(),Path(temp),'fixture_0001','test-only-key')
            op=str(uuid4());row={'operation_id':op,'vm_id':'fixture-owned-vm','name':'cw-demo-test','note':'fixture-owner'}
            def advance(seconds):clock[0]+=seconds
            with patch('run_pair.time.monotonic',side_effect=lambda:clock[0]),patch('run_pair.time.sleep',side_effect=advance):
                run_pair.connect_guest(session,row)
            self.assertEqual([x[0] for x in calls],['bootstrap','bootstrap-retry'])
            self.assertEqual(calls[0][1],calls[1][1])
            self.assertEqual(list(session.guests),[op])
            self.assertTrue(session.guest_connected(op))

    @patch('run_pair.sys.stdin')
    @patch('builtins.input')
    def test_console_inspection_happens_before_any_cleanup(self,read,stdin):
        stdin.isatty.return_value=True
        error=run_pair.GuestConnectionError({'name':'test-fixture-vm'})
        run_pair.hold_guest_for_diagnostics(error)
        read.assert_called_once()
        self.assertIn('очистки',read.call_args.args[0])
    @patch('run_pair.sleep_until')
    def test_connected_guest_is_not_sent_a_second_login_sequence(self,sleep):
        with tempfile.TemporaryDirectory() as temp:
            session=Session(None,Path(temp),'fixture_0001','test-only-key')
            op=str(uuid4());session.new_guest(op)
            session.guests[op].update(connected=True,loaded=True,stopped=False,
                samples=[{'monotonic':time.monotonic()} for _ in range(3)])
            session.control=lambda ops,value:None
            self.assertEqual(run_pair.bootstrap(session,[{'operation_id':op}]),[op])
        sleep.assert_not_called()
    def test_slow_healthy_sampling_needs_a_longer_diagnostic_window(self):
        with tempfile.TemporaryDirectory() as temp:
            session=Session(None,Path(temp),'fixture_0001','test-only-key')
            op=str(uuid4());session.new_guest(op)
            session.guests[op]['samples']=[{'monotonic':7.35*i,'cpu_busy_percent':100} for i in range(10)]
            self.assertFalse(session.evidence([op],15,33)[0]['load_coverage_valid'])
            self.assertTrue(session.evidence([op],15,55)[0]['load_coverage_valid'])
    def test_end_bracket_waits_for_each_guest(self):
        with tempfile.TemporaryDirectory() as temp:
            session=Session(None,Path(temp),'fixture_0001','test-only-key')
            ops=[str(uuid4()) for _ in range(2)]
            for op in ops:session.new_guest(op);session.guests[op]['samples']=[{'monotonic':100}]
            self.assertFalse(session.wait_end_samples(ops,101,timeout=.01))
            for op in ops:session.guests[op]['samples'].append({'monotonic':102})
            self.assertTrue(session.wait_end_samples(ops,101,timeout=.01))
    def test_heartbeat_also_delivers_the_stop_command(self):
        with tempfile.TemporaryDirectory() as temp:
            session=Session(None,Path(temp),'fixture_0001','test-only-key')
            op=str(uuid4());session.new_guest(op);token=session.guests[op]['token']
            query={'cpu':['100,0'],'available_kib':['200000'],'bytes':[str(192*1024**2)]}
            session.control([op],'RUN')
            self.assertEqual(session.guest_action(token,op,'beat',query),'RUN')
            session.control([op],'STOP')
            query['cpu']=['200,0']
            self.assertEqual(session.guest_action(token,op,'beat',query),'STOP')


class PreparationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.session=Session(None,Path(self.temp.name),'fixture_0001','test-only-key')
        self.id=self.session.issue_phase('without_pattern')
        self.prepared={'protocol':'vscode-open-edit-save-v2','run_id':self.id,'condition':'without_pattern',
            'probes':12,'period_ms':5000,'deadline_ms':2000,'warmup_operations':2,
            'preparation_scope':'before additional VM load','editor_version':'fixture-not-real'}
    def test_preparation_does_not_release_measured_operations(self):
        self.session.accept_prepared(self.id,self.prepared)
        self.assertEqual(self.session.phase_view()['state'],'prepare')
        self.assertNotIn('measurement',self.session.phase_view())
        self.assertEqual(self.session.phase['prepared'],self.prepared)
    def test_wrong_preparation_identity_is_rejected(self):
        self.prepared['run_id']='another_session'
        with self.assertRaisesRegex(RuntimeError,'identity'):self.session.accept_prepared(self.id,self.prepared)
    def test_measurement_cannot_start_without_verified_preparation(self):
        with self.assertRaisesRegex(RuntimeError,'prepared'):self.session.measure('without_pattern',[])
    def test_failed_phase_can_still_accept_its_diagnostic_archive(self):
        self.session.phase.update(state='failed',error='fixture timeout')
        data=fixture_archive(run_id=self.id)
        self.session.accept_result(self.id,data)
        self.assertEqual((self.session.folder/(self.id+'.zip')).read_bytes(),data)
        self.assertIsNone(self.session.phase['measurement'])
        log=[json.loads(line) for line in (self.session.folder/'client_events.jsonl').read_text().splitlines()]
        self.assertTrue(log[-1]['late'])
        self.session.accept_result(self.id,data)
    def test_unknown_archive_is_not_accepted(self):
        with self.assertRaisesRegex(RuntimeError,'unknown'):self.session.accept_result('other_run',fixture_archive())
    def test_editor_error_is_reported_before_any_vm_creation(self):
        self.session.accept_client_error(self.id,{'error':'fixture activation failed'})
        self.assertEqual(self.session.phase['client_error'],'fixture activation failed')


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.session=Session(None,Path(self.temp.name),'fixture_0001','test-only-key')
        self.id=self.session.issue_phase('without_pattern')
        self.archive=fixture_archive(run_id=self.id)
        self.measurement=read_measurement(self.archive,'without_pattern',self.id)
        self.receipt={'protocol':'vscode-open-edit-save-v2','run_id':self.id,'condition':'without_pattern',
            **self.measurement['observation']}
        self.session.phase.update(state='ready',prepared={'editor_version':self.measurement['editor_version']})

    def test_receipt_is_idempotent_and_does_not_change_any_outcome(self):
        self.session.accept_observed(self.id,self.receipt)
        received=self.session.phase['observation_at']
        self.session.accept_observed(self.id,self.receipt)
        self.assertEqual(self.session.phase['observation_at'],received)
        self.assertNotIn('measurement',self.session.phase)
        self.assertTrue((self.session.folder/(self.id+'_observed.json')).exists())

    def test_receipt_with_missing_outcomes_is_rejected(self):
        self.receipt['done']['recorded_probes']=11
        with self.assertRaisesRegex(RuntimeError,'planned measurement'):
            self.session.accept_observed(self.id,self.receipt)
        self.assertNotIn('observation_at',self.session.phase)

    def test_stale_receipt_cannot_close_a_later_phase(self):
        self.session.phase.update(id='another_0001')
        with self.assertRaisesRegex(RuntimeError,'inactive'):
            self.session.accept_observed(self.id,self.receipt)

    def test_archive_is_accepted_while_load_is_already_released(self):
        self.session.accept_observed(self.id,self.receipt)
        self.session.phase.update(state='collecting')
        self.session.accept_result(self.id,self.archive)
        self.assertIsNone(self.session.phase['result_error'])
        self.assertEqual(self.session.phase['measurement']['within_2s'],12)

    def test_archive_cannot_change_the_earlier_observation_receipt(self):
        self.receipt['done_sha256']='0'*64
        self.session.accept_observed(self.id,self.receipt)
        self.session.phase.update(state='collecting')
        self.session.accept_result(self.id,self.archive)
        self.assertIsNone(self.session.phase['measurement'])
        self.assertIn('conflicts',self.session.phase['result_error'])
        self.assertTrue((self.session.folder/(self.id+'.zip')).exists())

    def test_slow_export_is_outside_load_window_and_load_stops_before_upload(self):
        op=str(uuid4());self.session.new_guest(op)
        self.session.control([op],'RUN')
        def sample():
            at=time.monotonic()
            return {'monotonic':at,'cpu_busy_percent':100,'cpu_total':int(at*1000),
                    'cpu_idle':0,'memory_file_bytes':192*1024**2}
        first=sample();first['monotonic']-=.01;first['cpu_total']-=10
        self.session.guests[op]['samples']=[first]
        errors=[]
        released=[]
        def release_load():
            self.assertEqual(self.session.guests[op]['control'],'STOP')
            self.assertTrue(self.session.guests[op]['stopped'])
            released.append(True)
        def editor_and_guest():
            try:
                while 'released_at_utc' not in self.session.phase:time.sleep(.005)
                # Artificial rapid heartbeats exercise window boundaries, not real elapsed probe time.
                for _ in range(8):
                    with self.session.lock:self.session.guests[op]['samples'].append(sample())
                    time.sleep(.025)
                self.session.accept_observed(self.id,self.receipt)
                until=time.monotonic()+4
                while self.session.guests[op]['control']!='STOP':
                    if time.monotonic()>until:raise AssertionError('Load was held while awaiting the archive')
                    with self.session.lock:self.session.guests[op]['samples'].append(sample())
                    time.sleep(.025)
                self.session.guests[op]['stopped']=True
                while self.session.phase['state']!='collecting':time.sleep(.01)
                if not released:raise AssertionError('Collection started before VM memory was released')
                time.sleep(.15)
                self.session.accept_result(self.id,self.archive)
            except BaseException as error:errors.append(error)
        worker=threading.Thread(target=editor_and_guest,daemon=True);worker.start()
        result=self.session.measure('without_pattern',[op],release_load=release_load);worker.join(timeout=3)
        self.assertFalse(errors,errors)
        self.assertFalse(worker.is_alive())
        self.assertTrue(result['load_valid'])
        self.assertTrue(result['interval_load_valid'])
        self.assertTrue(result['observation_confirmed'])
        self.assertTrue(result['load_stop_confirmed'])
        self.assertLess(result['load_window_end_monotonic'],result['archive_received_monotonic'])
        self.assertEqual(result['load_window_end_monotonic'],self.session.phase['observation_at'])
        self.assertEqual(result['vscode']['within_2s'],12)


class ConsoleInputTests(unittest.TestCase):
    def test_wget_output_option_has_one_minus_and_a_released_shift(self):
        # PC AT set-1: minus=12, O=24, left shift=42; break codes add 128.
        self.assertEqual(scan_codes('-O'),[12,140,42,24,152,170])
        self.assertEqual(scan_codes('root\n'),[19,147,24,152,24,152,20,148,28,156])

    def test_every_printable_character_releases_keys_before_the_next_character(self):
        for character in map(chr,range(32,127)):
            events=scan_codes(character);pressed=set()
            for event in events:
                if event<128:
                    self.assertNotIn(event,pressed,character)
                    pressed.add(event)
                else:
                    self.assertIn(event-128,pressed,character)
                    pressed.remove(event-128)
            self.assertFalse(pressed,character)

    @patch('utm_base.subprocess.run')
    def test_bootstrap_rejects_non_ascii_before_sending_any_key(self,run):
        with self.assertRaisesRegex(ValueError,'ASCII'):
            bridge.UTM().call('bootstrap','vm','name','owner','echo Привет')
        run.assert_not_called()

    @patch('utm_base.subprocess.run')
    def test_console_command_is_sent_as_numeric_events_with_one_enter(self,run):
        run.return_value.returncode=0;run.return_value.stdout='SENT'
        bridge.UTM().call('bootstrap','vm','name','owner','wget -O /tmp/a http://192.168.64.1:8110/b/abc')
        encoded=run.call_args.args[0][-1]
        self.assertTrue(all(x.isdecimal() for x in encoded.split(',')))
        events=list(map(int,encoded.split(',')))
        self.assertEqual(events[-2:],[28,156])
        self.assertEqual(events.count(28),1)


if __name__=='__main__':unittest.main()
