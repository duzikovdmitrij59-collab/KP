"""Recorded-trace audit and mocked whole-controller runs; fixtures are not measurements."""
import copy
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import run_pair
from evidence_review import interval_evidence,phase_evidence_ok,review_previous,check_recovery_host,POLICY,MEMORY
from analyze_pair import read_measurement
from test_pair import FakeUTM,fixture_archive,message


def counters(idle_step=0):
    return [{'operation_id':'fixture-op','monotonic':t,'cpu_total':int(1000+100*t),
             'cpu_idle':int(idle_step*t),'memory_file_bytes':MEMORY} for t in (0,10,20,32.45,42,52,62,72)]


class CounterReviewTests(unittest.TestCase):
    def test_delivery_delay_is_distinguished_from_idle_guest_cpu(self):
        value=interval_evidence(counters(),1,61)
        self.assertTrue(value['interval_evidence_valid'])
        self.assertTrue(value['legacy_delivery_limit_exceeded'])
        self.assertAlmostEqual(value['max_delivery_gap_seconds'],12.45)
        self.assertEqual(value['min_interval_mean_cpu_percent'],100)

    def test_idle_cpu_cannot_pass_even_when_all_messages_arrive(self):
        value=interval_evidence(counters(90),1,61)
        self.assertFalse(value['interval_evidence_valid'])
        self.assertEqual(value['reason'],'interval_cpu_below_70_percent')

    def test_missing_final_boundary_is_not_forgiven(self):
        self.assertFalse(interval_evidence(counters()[:-2],1,61)['interval_evidence_valid'])

    def test_counter_reset_is_not_hidden_by_averaging(self):
        rows=counters();rows[3]['cpu_total']=1
        self.assertEqual(interval_evidence(rows,1,61)['reason'],'counter_reset_or_invalid_interval')

    def test_memory_must_match_at_every_sample(self):
        rows=counters();rows[3]['memory_file_bytes']=0
        self.assertEqual(interval_evidence(rows,1,61)['reason'],'memory_sample_mismatch')

    def test_sparse_two_point_trace_is_not_enough(self):
        self.assertFalse(interval_evidence(counters()[::6],1,61)['interval_evidence_valid'])

    @unittest.skipUnless((Path(run_pair.HERE)/'recovery_source.zip').is_file(), 'requires the private native archive')
    def test_recorded_baseline_is_kept_verbatim_with_its_failed_legacy_flag(self):
        source=Path(run_pair.HERE)/'recovery_source.zip';original=source.read_bytes()
        with tempfile.TemporaryDirectory() as temp:
            value=review_previous(source,temp,run_pair.RECOVERY_SHA256)
            self.assertEqual((Path(temp)/'baseline_source.zip').read_bytes(),original)
            self.assertFalse(value['phase']['load_valid'])
            self.assertTrue(value['recovery']['review_was_after_baseline'])
            self.assertTrue(value['recovery']['separate_runs'])
            self.assertEqual(value['phase']['vscode']['within_2s'],0)
            self.assertEqual(len(value['phase']['interval_load_evidence']),5)
            self.assertTrue(phase_evidence_ok(value['phase']))
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(),run_pair.RECOVERY_SHA256)

    @unittest.skipUnless((Path(run_pair.HERE)/'recovery_source.zip').is_file(), 'requires the private native archive')
    def test_a_different_source_cannot_be_substituted(self):
        with self.assertRaisesRegex(ValueError,'SHA-256'):
            review_previous(run_pair.HERE/'recovery_source.zip',expected_sha256='0'*64)

    def test_changed_mac_blocks_continuation(self):
        previous={'host':{'host_ram_bytes':'16'},'initial_inventory':[]}
        with self.assertRaisesRegex(ValueError,'configuration changed'):
            check_recovery_host(previous,{'host_ram_bytes':'8','initial_inventory':[]})


class WholeControllerTests(unittest.TestCase):
    def execute_fixture(self,resume):
        with tempfile.TemporaryDirectory(prefix='fixture-controller-not-a-measurement-') as name:
            root=Path(name);state=root/'state';state.mkdir()
            utm=FakeUTM();captured={};actions=[];adapters=[]
            def adapter_factory(*args,**kwargs):
                result=run_pair.AdapterOriginal(*args,**kwargs);adapters.append(result);return result
            def phase(folder,condition,identity,failed):
                archive=fixture_archive(condition,identity,failed=failed)
                (folder/(identity+'.zip')).write_bytes(archive)
                v=read_measurement(archive,condition,identity)
                return {'id':identity,'condition':condition,'archive':identity+'.zip',
                    'load_valid':False,'load_policy':POLICY,'interval_load_valid':True,'observation_confirmed':True,
                    'interval_load_evidence':[{'operation_id':'fixture-'+str(i),'interval_evidence_valid':True} for i in range(5 if condition=='without_pattern' else 1)],
                    'load_evidence':[{} for _ in range(5 if condition=='without_pattern' else 1)],
                    'load_window_start_monotonic':1,'load_window_end_monotonic':61,
                    'vscode':{k:x for k,x in v.items() if k not in ('rows','system','observation')}}
            def recovered(_path,folder,_hash):
                previous={'phase':phase(folder,'without_pattern','without_pattern_fixture_previous',12),
                    'recovery':{'separate_runs':True,'review_was_after_baseline':True},
                    'host':{'mac_model':'MacFixture','host_ram_bytes':'16','host_cpus':'10'},
                    'initial_inventory':utm.inventory()}
                return previous
            def scp_fixture(*args):
                if str(args[-1]).endswith('/sv_key'):Path(args[-1]).write_text('fixture-sv-key-longer-than-twenty-four-characters')
            def server_fixture(session):
                captured['session']=session;session.connected.set()
                class Server:
                    def serve_forever(self):pass
                    def shutdown(self):pass
                    def server_close(self):pass
                return Server()
            class Sampler:
                def __init__(self,*args):self.stop=threading.Event();self.thread=threading.Thread(target=lambda:None)
            def request_fixture(base,path,body=None,*args,**kwargs):
                adapter=adapters[0];adapter.submit(body,background=False);adapter.create(body['operation_id'])
                return 202,adapter.lookup(body['operation_id'])['object']
            def remote_fixture(action):
                actions.append(action)
                if action=='protected':
                    adapter=adapters[0];body=message();adapter.submit(body,background=False);adapter.create(body['operation_id'])
                    captured['protected_op']=body['operation_id']
            def download_fixture(name,dest):
                op=captured['protected_op'];vm=adapters[0].records[op]['vm_id']
                if name=='protected_admission.json':
                    return {'requests':[{'http_status':202,'response':{'operation_id':op}}]+[
                        {'http_status':409,'response':{'reason':'quota_exceeded'}} for _ in range(4)]}
                return {'requests':[{'id':op,'object_id':vm,'state':'completed'}],
                    'budgets':[{'scope':s,'allocated':run_pair.RESOURCE,'reserved':{k:0 for k in run_pair.RESOURCE}} for s in ('server','project:coursework')]}
            def measure_fixture(session,condition,ops,release_load=None):
                actions.append('measure:'+condition)
                value=phase(session.folder,condition,condition+'_'+session.id,12 if condition=='without_pattern' else 0)
                if release_load:release_load()
                return value
            def archive_fixture(folder):captured['report']=json.loads((folder/'experiment.json').read_text())
            original=run_pair.Adapter
            with ExitStack() as stack:
                for context in [
                    patch.object(run_pair,'AdapterOriginal',original,create=True),
                    patch.object(run_pair,'STATE',state),patch.object(run_pair,'UTM',return_value=utm),
                    patch.object(run_pair,'Adapter',side_effect=adapter_factory),
                    patch.object(run_pair,'preflight',return_value=utm.inventory()),
                    patch.object(run_pair,'ssh'),patch.object(run_pair,'scp',side_effect=scp_fixture),
                    patch.object(run_pair,'server_for',side_effect=server_fixture),
                    patch.object(run_pair,'HostSampler',Sampler),
                    patch.object(run_pair.subprocess,'check_output',side_effect=lambda args,**kw:{'hw.model':'MacFixture','hw.memsize':'16','hw.logicalcpu':'10'}[args[-1]]),
                    patch.object(run_pair,'remote',side_effect=remote_fixture),
                    patch.object(run_pair,'request',side_effect=request_fixture),
                    patch.object(run_pair,'download_remote',side_effect=download_fixture),
                    patch.object(run_pair,'connect_guest'),
                    patch.object(run_pair,'bootstrap',side_effect=lambda session,rows:[r['operation_id'] for r in rows]),
                    patch.object(run_pair.Session,'prepare_phase'),
                    patch.object(run_pair.Session,'measure',measure_fixture),
                    patch.object(run_pair,'sleep_until'),patch.object(run_pair,'collect_public_remote'),
                    patch.object(run_pair,'archive_report',side_effect=archive_fixture),
                    patch.object(run_pair,'review_previous',side_effect=recovered),
                ]:stack.enter_context(context)
                code=run_pair.start(continue_protected=resume)
            self.assertEqual(code,0)
            report=captured['report']
            self.assertEqual([x['condition'] for x in report['phases']],['without_pattern','protected'])
            self.assertEqual([x['vscode']['within_2s'] for x in report['phases']],[0,12])
            self.assertTrue(report['cleanup_complete'])
            self.assertTrue(report['protected_accounting_valid'])
            self.assertTrue(report['measurements_valid'])
            self.assertEqual(report['comparison']['availability_difference_pp'],100)
            self.assertFalse(utm.vms)
            self.assertEqual(actions[-1],'restore')
            self.assertEqual(sum(a=='clone' for a,_ in utm.calls),1 if resume else 6)
            self.assertEqual(actions.count('measure:without_pattern'),0 if resume else 1)
            self.assertEqual(actions.count('measure:protected'),1)
            if resume:
                self.assertTrue(report['comparison']['separate_runs'])
                self.assertIn('В этих измерениях',report['comparison']['conclusion'])
            return report

    def test_continue_creates_only_one_vm_and_collects_protected_case(self):self.execute_fixture(True)

    def test_full_run_collects_second_case_even_when_legacy_telemetry_check_failed(self):self.execute_fixture(False)


if __name__=='__main__':unittest.main()
