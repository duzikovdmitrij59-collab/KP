import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import io
import zipfile
import hashlib
from urllib.request import Request,urlopen
from urllib.error import HTTPError

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from run_disk import Session,server_for


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.session=Session('20261205_120000_deadbeef',self.tmp.name)
        self.server=server_for(self.session,('127.0.0.1',0))
        self.addCleanup(self.server.server_close);self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.base='http://127.0.0.1:'+str(self.server.server_port)

    def test_receipt_requires_auth_and_current_identity(self):
        with self.assertRaises(HTTPError)as e:urlopen(self.base+'/client/phase',timeout=2)
        self.assertEqual(e.exception.code,401)
        self.session.set_phase('prepare',id='actual_phase_123')
        req=Request(self.base+'/client/prepared/other_phase_123',data=b'{}',headers={'Authorization':'Bearer '+self.session.token})
        with self.assertRaises(HTTPError)as e:urlopen(req,timeout=2)
        self.assertEqual(e.exception.code,409)
        self.assertFalse(self.session.receipts)

    def test_retry_is_idempotent_but_conflicting_receipt_is_rejected(self):
        self.session.set_phase('prepare',id='actual_phase_123')
        data={'warmups':2}
        self.session.accept('prepared','actual_phase_123',data)
        self.session.accept('prepared','actual_phase_123',data)
        with self.assertRaises(ValueError):self.session.accept('prepared','actual_phase_123',{'warmups':3})
        self.assertEqual(len(self.session.receipts),1)

    def diagnostic_zip(self,files):
        out=io.BytesIO()
        with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED)as z:
            for name,value in files.items():z.writestr(name,value)
        return out.getvalue()

    def test_preflight_announces_current_revision_and_registers_client_before_pool_creation(self):
        req=Request(self.base+'/client/phase',headers={'Authorization':'Bearer '+self.session.token})
        value=json.load(urlopen(req,timeout=2))
        self.assertEqual(value['session_id'],self.session.id)
        self.assertEqual(value['client_revision'],5)
        self.assertTrue(self.session.client_seen)
        self.assertIsNone(self.session.system)

    def test_controller_json_declares_utf8_and_preserves_a_russian_failure_message(self):
        self.session.set_phase('failed',error='Контроль: файл временно занят')
        req=Request(self.base+'/client/phase',headers={'Authorization':'Bearer '+self.session.token})
        with urlopen(req,timeout=2)as response:
            self.assertEqual(response.headers.get_content_charset(),'utf-8')
            value=json.loads(response.read().decode('utf-8'))
        self.assertEqual(value['error'],'Контроль: файл временно занят')

    def test_preparation_failure_still_accepts_complete_diagnostics_and_cleanup(self):
        raw=self.diagnostic_zip({'cleanup.json':'{"verified":true}','create.stdout.txt':'native command succeeded'})
        self.session.accept('error','',{'error':'fixture preparation failure','script_stack':'fixture'})
        req=Request(self.base+'/client/diagnostics',data=raw,headers={'Authorization':'Bearer '+self.session.token,'Content-Type':'application/zip'})
        receipt=json.load(urlopen(req,timeout=2))
        self.assertEqual(receipt['sha256'],hashlib.sha256(raw).hexdigest())
        self.assertEqual((Path(self.tmp.name)/'windows_diagnostics.zip').read_bytes(),raw)
        self.session.accept('finished','',{'cleanup':{'verified':True,'vhd_removed':True}})
        self.assertTrue(self.session.wait('finished',timeout=.01,ignore_error=True)['cleanup']['verified'])
        self.assertTrue(self.session.client_seen)
        self.assertIsNone(self.session.system)

    def test_diagnostics_retry_is_identical_and_conflicts_are_retained(self):
        raw=self.diagnostic_zip({'client_error.json':'{"error":null}'})
        self.session.accept_diagnostics(raw);self.session.accept_diagnostics(raw)
        with self.assertRaises(ValueError):self.session.accept_diagnostics(self.diagnostic_zip({'client_error.json':'changed'}))
        self.assertEqual((Path(self.tmp.name)/'windows_diagnostics.zip').read_bytes(),raw)

    def test_unowned_disk_images_paths_and_oversized_diagnostics_are_rejected(self):
        for name in('../outside.txt','C:/outside.txt','/outside.txt','pool.vhd','phase/disk.raw'):
            with self.subTest(name=name),self.assertRaises(ValueError):self.session.accept_diagnostics(self.diagnostic_zip({name:'fixture'}))
        with self.assertRaises(ValueError):self.session.accept_diagnostics(self.diagnostic_zip({'huge.log':b'0'*(33*1024**2)}))
        with self.assertRaises(ValueError):self.session.accept_diagnostics(b'not a zip')
        self.assertIsNone(self.session.diagnostics_sha256)

    def test_windows_bundle_has_a_separate_bounded_pool_and_no_cluster_secrets(self):
        import zipfile,io
        with zipfile.ZipFile(io.BytesIO(self.session.windows_zip))as z:
            self.assertIn('windows/Pool.ps1',z.namelist())
            self.assertIn('windows/Start-Disk.cmd',z.namelist())
            self.assertEqual(json.loads(z.read('windows/connection.json'))['api'],'http://192.168.64.1:8120')
            self.assertFalse(any('secrets/'in n or n.endswith('sv_key')for n in z.namelist()))


if __name__=='__main__':unittest.main()
