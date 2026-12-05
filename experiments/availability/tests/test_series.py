import copy
from contextlib import ExitStack
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4
import zipfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import run_pair as pair
import run_series as series
from analyze_series import analyze_folder, analyze_phase
from series_plan import make_plan, phase_id, plan_hash, validate_plan
from test_pair import FakeUTM, fixture_archive, message
import test_pair as pair_tests


class PlanTests(unittest.TestCase):
    def test_orders_alternate_and_each_pair_has_both_conditions(self):
        for first in ('protected','without_pattern'):
            plan=make_plan(first);steps=plan['phases']
            self.assertEqual(len(steps),8)
            self.assertEqual([x['vm_count'] for x in (steps[0],steps[-1])],[0,3])
            orders=[]
            for repeat in range(1,4):
                values=[s for s in steps if s['repeat']==repeat]
                self.assertEqual({s['condition'] for s in values},{'protected','without_pattern'})
                orders.append(values[0]['condition'])
            self.assertEqual(orders[0],orders[2]);self.assertNotEqual(orders[0],orders[1])
            self.assertEqual(len({phase_id('20261205_120000_1234abcd',s) for s in steps}),8)

    def test_changed_threshold_or_missing_repeat_cannot_be_relabelled_as_the_same_plan(self):
        plan=make_plan();validate_plan(plan,plan_hash(plan))
        for mutate in (lambda p:p.update(deadline_ms=5000),lambda p:p['phases'].pop()):
            changed=copy.deepcopy(plan);mutate(changed)
            with self.assertRaises(ValueError):validate_plan(changed,plan_hash(changed))

    def test_series_windows_bundle_keeps_old_protocol_and_extends_the_session(self):
        with tempfile.TemporaryDirectory() as temp:
            session=series.SeriesSession(None,Path(temp),'20261205_120000_1234abcd','fixture-key')
            with zipfile.ZipFile(io.BytesIO(session.windows_zip)) as z:
                value=json.loads(z.read('windows/connection.json'))
                self.assertEqual(value['session_timeout_minutes'],150)
                self.assertTrue(value['require_editor_cleanup'])
                self.assertIn('windows/Owned-Editor.ps1',z.namelist())
            for index,step in enumerate(make_plan()['phases'],1):
                session.step=step;session.step_index=index
                identity=session.issue_phase(step['condition'])
                self.assertEqual(identity,phase_id(session.id,step))
                self.assertEqual(session.phase_view()['index'],index)
            with self.assertRaisesRegex(RuntimeError,'already issued'):session.issue_phase(step['condition'])


class RepeatedPhaseObservationTests(pair_tests.ObservationTests):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.session=series.SeriesSession(None,Path(self.temp.name),'fixture_0001','test-only-key')
        self.session.step=make_plan()['phases'][1];self.session.step_index=2
        self.id=self.session.issue_phase('without_pattern')
        self.archive=fixture_archive(run_id=self.id)
        self.measurement=pair_tests.read_measurement(self.archive,'without_pattern',self.id)
        self.receipt={'protocol':'vscode-open-edit-save-v2','run_id':self.id,'condition':'without_pattern',
                      **self.measurement['observation']}
        self.session.phase.update(state='ready',prepared={'editor_version':self.measurement['editor_version']})


class SeriesControllerTests(unittest.TestCase):
    def execute_fixture(self,failed_without=12,failed_protected=0,control_failed=0,break_instrument=False,break_load=False,restore_failure=False,first='without_pattern',recover_cleanup=False):
        temp=tempfile.TemporaryDirectory(prefix='series-test-not-native-measurement-');self.addCleanup(temp.cleanup)
        root=Path(temp.name);state=root/'state';state.mkdir();utm=FakeUTM()
        captured={};actions=[];adapters=[];ledger={};admission={}
        original=pair.Adapter

        def adapter_factory(*args,**kwargs):
            value=original(*args,**kwargs);adapters.append(value);return value

        def budget(allocated=False,reserved=False):
            return [{'scope':scope,'limits':{'vm_count':1,'disk_bytes':16*1024**3,'ram_mib':2048,'cpu_mcpu':4000},
                     'allocated':dict(pair.RESOURCE) if allocated else {k:0 for k in pair.RESOURCE},
                     'reserved':dict(pair.RESOURCE) if reserved else {k:0 for k in pair.RESOURCE}}
                    for scope in ('server','project:coursework')]

        def remote(action):
            actions.append(action)
            if action=='restore' and restore_failure:raise RuntimeError('fixture restore failure')
            if action in ('setup','reset'):
                self.assertFalse(any(r['state']!='deleted' for r in adapters[0].records.values()))
                ledger.clear();ledger.update(requests=[],budgets=budget())
            elif action=='protected':
                adapter=adapters[0];body=message();op=body['operation_id']
                admission.clear();admission.update({'requests':[
                    {'http_status':202,'response':{'operation_id':op}}]+[
                    {'http_status':409,'response':{'reason':'quota_exceeded'}} for _ in range(4)],
                    'before_execution':{'budgets':budget(reserved=True)}})
                adapter.submit(body,background=False);adapter.create(op)
                vm=adapter.records[op]['vm_id']
                ledger.clear();ledger.update(requests=[{'id':op,'object_id':vm,'state':'completed'}],budgets=budget(allocated=True))

        def scp(*args):
            if str(args[-1]).endswith('/sv_key'):Path(args[-1]).write_text('fixture-sv-key-longer-than-twenty-four-characters')

        def download(name,dest):
            value=admission if name=='protected_admission.json' else ledger
            Path(dest).write_text(json.dumps(value));return copy.deepcopy(value)

        def server_for(session):
            captured['session']=session;session.connected.set()
            class Server:
                def serve_forever(self):pass
                def shutdown(self):pass
                def server_close(self):pass
            return Server()

        def request(base,path,body=None,*args,**kwargs):
            adapter=adapters[0];adapter.submit(body,background=False);adapter.create(body['operation_id'])
            return 202,adapter.lookup(body['operation_id'])['object']

        def prepare(session,condition):
            session.issue_phase(condition)
            session.phase['prepared']={'editor_version':'test-fixture-not-a-real-editor'}

        def connect(session,row):
            session.new_guest(row['operation_id'])

        def measure(session,condition,ops,release_load=None):
            step=session.step;identity=session.phase['id'];start=session.step_index*1000.;end=start+62
            failed=control_failed if step['kind']=='control' else (failed_protected if condition=='protected' else failed_without)
            source=fixture_archive(condition,identity,failed)
            raw=io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(source)) as z, zipfile.ZipFile(raw,'w') as dest:
                ready=z.read('ready.json');done=z.read('done.json')
                for name in z.namelist():
                    if break_instrument and step['key'].startswith('r1') and name=='events.jsonl':continue
                    dest.writestr(name,z.read(name))
                dest.writestr('editor_cleanup.json',json.dumps({'verified':True}))
            (session.folder/(identity+'.zip')).write_bytes(raw.getvalue())
            proof={'ready_sha256':hashlib.sha256(ready).hexdigest(),'done_sha256':hashlib.sha256(done).hexdigest()}
            (session.folder/(identity+'_observed.json')).write_text(json.dumps({'observation':proof}))
            with (session.folder/'guest_metrics.jsonl').open('a') as out:
                for op in ops:
                    for offset in range(-1,66,3):
                        out.write(json.dumps({'operation_id':op,'monotonic':start+offset,
                            'cpu_total':100000+100*offset,'cpu_idle':1000+90*offset if break_load else 1000,
                            'memory_file_bytes':192*1024**2})+'\n')
            with (session.folder/'host_metrics.jsonl').open('a') as out:
                for offset in range(1,60,3):
                    out.write(json.dumps({'monotonic':start+offset,'cpu_busy_percent':54 if condition=='protected' else 97})+'\n')
            release_load()
            return {'id':identity,'condition':condition,'archive':identity+'.zip',
                    'load_window_start_monotonic':start,'load_window_end_monotonic':end,'observation_confirmed':True}

        class Sampler:
            def __init__(self,*args):self.stop=threading.Event();self.thread=threading.Thread(target=lambda:None)

        def save(folder):captured['folder']=folder

        with ExitStack() as stack:
            for context in [
                patch.object(pair,'STATE',state),patch.object(pair,'UTM',return_value=utm),
                patch.object(pair,'Adapter',side_effect=adapter_factory),patch.object(pair,'preflight',return_value=utm.inventory()),
                patch.object(pair,'ssh'),patch.object(pair,'scp',side_effect=scp),patch.object(pair,'server_for',side_effect=server_for),
                patch.object(pair,'HostSampler',Sampler),patch.object(pair,'remote',side_effect=remote),
                patch.object(pair,'request',side_effect=request),patch.object(pair,'download_remote',side_effect=download),
                patch.object(pair,'connect_guest',side_effect=connect),
                patch.object(pair,'bootstrap',side_effect=lambda s,rows:[r['operation_id'] for r in rows]),
                patch.object(series.SeriesSession,'prepare_phase',prepare),patch.object(series.SeriesSession,'measure',measure),
                patch.object(pair,'sleep_until'),patch.object(pair,'collect_public_remote'),
                patch.object(series,'archive_report',side_effect=save),patch.object(series.secrets,'choice',return_value=first),
                patch.object(series.subprocess,'check_output',side_effect=lambda args,**kw:{'hw.model':'MacFixture','hw.memsize':'16','hw.logicalcpu':'10'}[args[-1]])
            ]:stack.enter_context(context)
            code=series.start()
            if recover_cleanup:
                restore_failure=False
                code=series.start(cleanup=True)
        folder=captured['folder'];report=json.loads((folder/'experiment.json').read_text())
        summary=analyze_folder(folder)
        self.assertFalse(utm.vms)
        self.assertEqual(actions[-1],'restore')
        return code,report,summary,folder,utm,state

    def test_all_eight_phases_run_with_fresh_vms_and_each_ledger_is_reset(self):
        code,report,result,folder,utm,state=self.execute_fixture()
        self.assertEqual(code,0);self.assertTrue(result['complete_and_valid'])
        self.assertEqual(len(result['phases']),8)
        self.assertEqual([p['difference_pp'] for p in result['pairs']],[100,100,100])
        self.assertEqual(sum(a=='clone' for a,_ in utm.calls),21)
        self.assertEqual(len({i for r in result['phases'] for i in r['vm_ids']}),21)
        self.assertFalse((state/'active.json').exists())
        for name in ('series_summary.csv','series_summary.json','report.html','availability_repeats.svg','availability_load.svg'):
            self.assertTrue((folder/name).is_file())

    def test_no_improvement_is_a_valid_result_and_is_not_retried(self):
        code,report,result,folder,utm,state=self.execute_fixture(failed_without=0,failed_protected=0)
        self.assertEqual(code,0);self.assertEqual([p['difference_pp'] for p in result['pairs']],[0,0,0])
        self.assertEqual(sum(a=='clone' for a,_ in utm.calls),21)

    def test_reverse_first_order_resets_the_protected_ledger_before_direct_creation(self):
        code,report,result,folder,utm,state=self.execute_fixture(first='protected')
        self.assertEqual(code,0);self.assertTrue(result['complete_and_valid'])
        self.assertEqual([r['condition'] for r in result['phases'][1:3]],['protected','without_pattern'])
        self.assertEqual(sum(a=='clone' for a,_ in utm.calls),21)

    def test_worse_protected_result_is_kept(self):
        code,report,result,folder,utm,state=self.execute_fixture(failed_without=0,failed_protected=6)
        self.assertEqual(code,0);self.assertEqual([p['difference_pp'] for p in result['pairs']],[-50,-50,-50])

    def test_unloaded_control_failure_stops_before_creating_a_vm(self):
        code,report,result,folder,utm,state=self.execute_fixture(control_failed=1)
        self.assertEqual(code,1);self.assertFalse(result['control_ok'])
        self.assertEqual(result['recorded_phases'],1)
        self.assertFalse(any(a=='clone' for a,_ in utm.calls));self.assertTrue(report['cleanup_complete'])

    def test_instrument_failure_is_not_counted_as_zero_availability(self):
        code,report,result,folder,utm,state=self.execute_fixture(break_instrument=True)
        self.assertEqual(code,1);self.assertEqual(result['recorded_phases'],2)
        self.assertFalse(result['phases'][1]['measurement_valid'])
        self.assertNotIn('availability_percent',result['phases'][1])
        self.assertTrue(report['cleanup_complete'])

    def test_missing_load_evidence_is_visible_and_blocks_the_final_conclusion(self):
        code,report,result,folder,utm,state=self.execute_fixture(break_load=True)
        self.assertEqual(code,1);self.assertEqual(result['recorded_phases'],8)
        self.assertTrue(result['phases'][0]['valid'])
        self.assertTrue(all(not r['valid'] for r in result['phases'][1:]))
        self.assertFalse(result['complete_and_valid'])

    def test_restore_failure_keeps_the_recovery_marker(self):
        code,report,result,folder,utm,state=self.execute_fixture(restore_failure=True)
        self.assertEqual(code,1);self.assertTrue((state/'active.json').exists())
        self.assertFalse(report['cleanup_complete']);self.assertFalse(result['complete_and_valid'])

    def test_cleanup_can_recover_after_a_control_failure_without_erasing_that_result(self):
        code,report,result,folder,utm,state=self.execute_fixture(control_failed=1,restore_failure=True,recover_cleanup=True)
        self.assertEqual(code,0);self.assertFalse((state/'active.json').exists())
        self.assertTrue(report['cleanup_complete']);self.assertIn('Контроль',report['error'])
        self.assertFalse(result['complete_and_valid'])

    def test_raw_load_and_archive_receipt_are_rechecked_instead_of_trusting_flags(self):
        code,report,result,folder,utm,state=self.execute_fixture()
        data=json.loads((folder/'experiment.json').read_text());phase=data['phases'][1]
        proof=folder/(phase['id']+'_observed.json');value=json.loads(proof.read_text())
        value['observation']['ready_sha256']='0'*64;proof.write_text(json.dumps(value))
        modified=analyze_folder(folder)
        self.assertFalse(modified['complete_and_valid']);self.assertIn('differs',modified['phases'][1]['errors'][0])

    def test_bad_secondary_host_telemetry_does_not_replace_valid_vscode_results(self):
        code,report,result,folder,utm,state=self.execute_fixture()
        (folder/'host_metrics.jsonl').write_text('malformed telemetry\n')
        modified=analyze_folder(folder)
        self.assertTrue(modified['complete_and_valid'])
        self.assertTrue(all(not r['host_cpu']['valid'] for r in modified['phases']))
        self.assertEqual([p['difference_pp'] for p in modified['pairs']],[100,100,100])


if __name__=='__main__':unittest.main()
