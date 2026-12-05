"""Bounded real UTM adapter. Python standard library; run on the Mac."""
import copy
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import platform
import plistlib
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import UUID, uuid4
from console_keys import encode as encode_console_keys

HERE = Path(__file__).resolve().parent
STATE = Path.home() / 'Library/Application Support/CourseworkAvailabilityPair'
TEMPLATE = '94643E95-65C4-4E50-8D11-E6EF255D169C'
TEMPLATE_NAME = 'cw-template'
BIND = '192.168.64.1'
PORT = 8110
ORIGINALS = {'EA9BF086-D20D-4F19-AEDA-F6260F5207F3',
             '0CE5237D-7678-4116-BDDA-29F90E3EBEDC',
             '68062A0F-8B88-4D36-8FAE-699BE0DEA78E',
             '6B8BAFAD-D2C4-4BA3-87D3-85BD9B997020', TEMPLATE}
RESOURCE = {'vm_count':1, 'disk_bytes':4*1024**3, 'ram_mib':512, 'cpu_mcpu':1000}

def atomic(path, value):
    path = Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
    os.chmod(temporary,0o600);os.replace(temporary,path)

def now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())

class UTM:
    def __init__(self, state=STATE):
        self.state=Path(state)
        self.bundles={}

    def call(self, action, *arguments, timeout=30):
        if action in ('bootstrap','bootstrap-retry'):
            if len(arguments)!=4:raise ValueError('Invalid console bootstrap arguments')
            arguments=(*arguments[:3],encode_console_keys(str(arguments[3])+'\n'))
        result=subprocess.run(['/usr/bin/osascript',str(HERE/'utm.applescript'),
                              action,*map(str,arguments)],capture_output=True,text=True,timeout=timeout)
        if result.returncode:
            raise RuntimeError((result.stderr or 'UTM command failed').strip()[:800])
        return result.stdout.strip()

    def inspect(self, vm_id, record=None):
        data=self.call('inspect-owned',vm_id,record['name'],record['note']) if record else self.call('inspect',vm_id)
        fields=data.split('\t')
        if len(fields)!=7:raise RuntimeError('Unexpected UTM configuration response')
        vm_id=str(UUID(fields[0])).upper()
        return {'id':vm_id,'name':fields[1],'status':fields[2],
                'memory_mib':int(fields[3]),'cpus':int(fields[4]),
                'disk_mib':disk_size_mib(self.bundle(vm_id)),
                'backend':fields[5],'accelerated':fields[6]}

    def roots(self):
        home=Path.home()
        paths=[home/'Library/Containers/com.utmapp.UTM/Data/Documents',
               home/'Documents',home/'Downloads',home/'Desktop']
        saved=self.state/'template-path.txt'
        if saved.exists():paths.insert(0,Path(saved.read_text().strip()).parent)
        return paths

    def bundle(self, vm_id):
        vm_id=str(UUID(vm_id)).upper()
        cached=self.bundles.get(vm_id)
        if cached and bundle_uuid(cached)==vm_id:return cached
        for root in self.roots():
            if not root.is_dir():continue
            for path,dirs,files in os.walk(root,followlinks=False):
                current=Path(path)
                if current.suffix=='.utm':
                    dirs[:]=[]
                    if bundle_uuid(current)==vm_id:
                        self.bundles[vm_id]=current
                        return current
                elif len(current.relative_to(root).parts)>=3:dirs[:]=[]
                else:dirs[:]=[d for d in dirs if not d.startswith('.')]
        raise RuntimeError('Не найден файл ВМ '+vm_id+'. В UTM: правой кнопкой по cw-template → Показать в Finder. Перетащите файл .utm в окно запуска адаптера.')

    def inventory(self):
        result=[]
        for line in self.call('list').splitlines():
            fields=line.split('\t')
            if len(fields)!=3:raise RuntimeError('Unexpected UTM inventory response')
            result.append({'id':str(UUID(fields[0])).upper(),'name':fields[1],'status':fields[2]})
        return result

def bundle_uuid(path):
    try:
        with (Path(path)/'config.plist').open('rb') as f:config=plistlib.load(f)
        return str(UUID(config['Information']['UUID'])).upper()
    except (OSError,ValueError,KeyError,TypeError,plistlib.InvalidFileException):return None

def disk_size_mib(bundle):
    """Read logical disk size, not the sparse file's space on the host."""
    bundle=Path(bundle)
    with (bundle/'config.plist').open('rb') as f:config=plistlib.load(f)
    total=0
    for drive in config['Drive']:
        image=drive.get('ImageName')
        if not image:continue  # External boot ISO has no ImageName in UTM 5.
        if drive.get('ImageType')!='Disk':
            raise RuntimeError('Unsupported internal drive type')
        if Path(image).name!=image:raise RuntimeError('Invalid internal disk path')
        disk=bundle/'Data'/image
        if not disk.is_file() or disk.is_symlink():raise RuntimeError('Internal disk is not a regular file')
        with disk.open('rb') as f:header=f.read(32)
        if header[:4]==b'QFI\xfb':
            if len(header)!=32 or struct.unpack('>I',header[4:8])[0] not in (2,3):raise RuntimeError('Unsupported qcow2 header')
            total+=struct.unpack('>Q',header[24:32])[0]
        elif disk.suffix.lower() in ('.raw','.img'):total+=disk.stat().st_size
        else:raise RuntimeError('Unrecognized virtual disk format')
    if not total or total%(1024**2):raise RuntimeError('Invalid virtual disk capacity')
    return total//1024**2

def valid_configuration(row, template=False):
    if (row['memory_mib'],row['cpus'],row['disk_mib'],row['backend'],row['accelerated']) != (512,1,4096,'qemu','true'):
        raise RuntimeError('Expected 512 MiB RAM, 1 vCPU, 4096 MiB disk, QEMU with acceleration; got '+json.dumps(row,ensure_ascii=False))
    if template and (row['id']!=TEMPLATE or row['name']!=TEMPLATE_NAME or row['status']!='stopped'):
        raise RuntimeError('cw-template must have its recorded UUID and be stopped')

def validate_request(body):
    if not isinstance(body,dict) or set(body)!={'operation_id','params','resource'}:raise ValueError('invalid_message')
    op=str(UUID(body['operation_id']))
    p=body['params']
    expected={'project_id':'coursework','template_id':'base-vm','vcpu_count':1,
              'cpu_limit_mcpu':1000,'ram_mib':512,'disk_max_gib':4}
    if p!=expected or body['resource']!=RESOURCE:raise ValueError('unsupported_template_configuration')
    if any(type(p[k]) is not int for k in ('vcpu_count','cpu_limit_mcpu','ram_mib','disk_max_gib')):raise ValueError('invalid_numeric_type')
    if any(type(v) is not int for v in body['resource'].values()):raise ValueError('invalid_numeric_type')
    return op,hashlib.sha256(json.dumps(body,sort_keys=True).encode()).hexdigest()

class Adapter:
    def __init__(self, state=STATE, utm=None):
        self.state=Path(state);self.state.mkdir(parents=True,exist_ok=True)
        self.path=self.state/'operations.json';self.lock=threading.RLock()
        self.utm=utm or UTM(state)
        self.records=json.loads(self.path.read_text()) if self.path.exists() else {}
        self.inflight=set();self.health=None
        for row in self.records.values():
            if row['state'] not in ('deleted','uncertain'):
                row['state']='uncertain'
        if self.records:self.save()
        token=self.state/'owner-token'
        if not token.exists():token.write_text(uuid4().hex);os.chmod(token,0o600)
        self.owner=token.read_text().strip()

    def save(self):atomic(self.path,self.records)

    def event(self,kind,**data):
        entry={'at':now(),'event':kind,**data}
        with self.lock:
            with (self.state/'events.jsonl').open('a') as out:out.write(json.dumps(entry,ensure_ascii=False)+'\n')
        print(json.dumps(entry,ensure_ascii=False),flush=True)

    def ready(self):
        row=self.utm.inspect(TEMPLATE);valid_configuration(row,template=True)
        result={'ready':True,'backend':'utm','real_vms':True,'template':row,'checked_at':now()}
        with self.lock:self.health=result
        return result

    def cached_health(self):
        with self.lock:return copy.deepcopy(self.health or {'ready':False,'backend':'utm','real_vms':True})

    def submit(self, body, background=True):
        op,digest=validate_request(body)
        with self.lock:
            if op in self.records:
                if self.records[op]['digest']!=digest:raise ValueError('operation_conflict')
                return self.lookup(op)
            if sum(r['state']!='deleted' for r in self.records.values()) >= 5:
                # This is a physical fail-safe. A second SD admission makes the
                # demonstration fail; it is never counted as a quota-test pass.
                raise ValueError('physical_experiment_guard_five_vms')
            if not self.health or not self.health.get('ready'):raise RuntimeError('UTM preflight is not ready')
            self.records[op]={'operation_id':op,'digest':digest,'name':'cw-demo-avail-'+UUID(op).hex,
                'note':'cw-demo-owner:'+self.owner+' op:'+op,'state':'planned','vm_id':None,
                'resource':copy.deepcopy(RESOURCE),'created_at':now()}
            self.save()
            self.event('CREATE_ACCEPTED_BY_ADAPTER',operation_id=op)
            self.inflight.add(op)
            if background:threading.Thread(target=self.create,args=(op,),daemon=True).start()
        return self.lookup(op)

    def configure_network(self,row,vm_id):
        if not row.get('network_configured'):
            self.utm.call('network',vm_id,row['name'],row['note'],'02:'+':'.join(UUID(vm_id).hex[j:j+2] for j in range(0,10,2)))
            with self.lock:row['network_configured']=True;self.save()

    def create(self,op):
        with self.lock:
            row=self.records[op];row['state']='clone_requested';self.save()
        self.event('UTM_CLONE_REQUESTED',operation_id=op,template_uuid=TEMPLATE)
        try:
            self.ready()  # Recheck the stopped template immediately before cloning.
            vm_id=str(UUID(self.utm.call('clone',TEMPLATE,row['name'],row['note'],timeout=170))).upper()
            if vm_id in ORIGINALS:raise RuntimeError('UTM returned a protected UUID')
            with self.lock:row['vm_id']=vm_id;row['state']='created';self.save()
            actual=self.utm.inspect(vm_id,row);valid_configuration(actual)
            self.event('UTM_VM_CREATED',operation_id=op,vm_id=vm_id)
            self.configure_network(row,vm_id)
            self.utm.call('start',vm_id,row['name'],row['note'],timeout=40)
            deadline=time.monotonic()+45
            while time.monotonic()<deadline:
                actual=self.utm.inspect(vm_id,row);valid_configuration(actual)
                if actual['status']=='started':
                    with self.lock:row['state']='running';row['actual']=actual;row['ever_started']=True;self.save()
                    self.event('UTM_VM_STARTED',operation_id=op,vm_id=vm_id,guest_boot_verified=False)
                    return
                time.sleep(1)
            raise RuntimeError('UTM did not reach started state within 45 s')
        except Exception as error:
            with self.lock:row['state']='uncertain';row['error']=str(error)[:800];self.save()
            self.event('UTM_RESULT_UNCERTAIN',operation_id=op,detail=str(error)[:800])
        finally:
            with self.lock:self.inflight.discard(op)

    def reconcile(self,row):
        if row['state']=='deleted' or row['operation_id'] in self.inflight:return
        vm_id=row.get('vm_id')
        if not vm_id:
            found=self.utm.call('find',row['name'],row['note'])
            if found=='ABSENT':return
            vm_id=str(UUID(found)).upper()
            if vm_id in ORIGINALS:raise RuntimeError('Protected UUID')
            row['vm_id']=vm_id
        actual=self.utm.inspect(vm_id,row);valid_configuration(actual)
        row['actual']=actual
        if actual['status']=='started':row['state']='running';row['ever_started']=True
        elif actual['status']=='stopped' and not row.get('ever_started'):
            self.configure_network(row,vm_id)
            self.utm.call('start',vm_id,row['name'],row['note'],timeout=40)
            row['state']='uncertain'
        else:row['state']='uncertain'
        self.save()

    def refresh(self):
        with self.lock:
            for row in self.records.values():
                if row['state']=='deleted' or row['operation_id'] in self.inflight:continue
                try:self.reconcile(row)
                except Exception as error:
                    row['state']='uncertain';row['error']=str(error)[:800];self.save()

    def lookup(self,op):
        with self.lock:
            row=self.records.get(op)
            obj=None
            if row and row['state']=='running':
                obj={'operation_id':op,'object_id':row['vm_id'],'running':True,
                     'resource':row['resource'],'backend':'utm','guest_boot_verified':False}
            return {'object':obj,'definitive_absence':False,'backend':'utm'}

    def snapshot(self):
        with self.lock:
            rows=copy.deepcopy(list(self.records.values()))
            for row in rows:row.pop('note',None);row.pop('digest',None)
        return {'backend':'utm','real_vms':True,'records':rows,'inventory':self.utm.inventory(),
                'active_records':sum(r['state']!='deleted' for r in rows)}

    def cleanup(self):
        deleted=[]
        with self.lock:
            for row in self.records.values():
                if row['state']=='deleted':continue
                if row['operation_id'] in self.inflight:raise RuntimeError('Creation is still pending; cleanup deferred')
                vm_id=row.get('vm_id')
                if not vm_id:
                    found=self.utm.call('find',row['name'],row['note'])
                    if found!='ABSENT':vm_id=str(UUID(found)).upper();row['vm_id']=vm_id;self.save()
                if not vm_id or vm_id in ORIGINALS:raise RuntimeError('No confirmed disposable UUID; no deletion made')
                self.utm.call('inspect-owned',vm_id,row['name'],row['note'])
                self.utm.call('stop',vm_id,row['name'],row['note'])
                deadline=time.monotonic()+30
                while self.utm.call('inspect-owned',vm_id,row['name'],row['note']).split('\t')[2]!='stopped':
                    if time.monotonic()>deadline:raise RuntimeError('Demo VM has not stopped')
                    time.sleep(.5)
                self.utm.call('delete',vm_id,row['name'],row['note'])
                if self.utm.call('find',row['name'],row['note'])!='ABSENT':raise RuntimeError('Deletion is not confirmed')
                row['state']='deleted';self.save();deleted.append(vm_id)
                self.event('UTM_VM_DELETED',operation_id=row['operation_id'],vm_id=vm_id)
        return {'deleted':deleted,'active_records':0}

def serve():
    if platform.system()!='Darwin':raise RuntimeError('Run the real UTM adapter on macOS')
    import fcntl
    STATE.mkdir(parents=True,exist_ok=True);os.chmod(STATE,0o700)
    guard=(STATE/'server.lock').open('a');fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
    key=(STATE/'sv_key').read_text().strip()
    if len(key)<24:raise RuntimeError('Missing SV credential')
    adapter=Adapter();report=adapter.ready();atomic(STATE/'preflight.json',report)
    print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)
    stopping=threading.Event()
    def refresh():
        while not stopping.wait(1):
            adapter.refresh()
    threading.Thread(target=refresh,daemon=True).start()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def reply(self,status,body):
            raw=json.dumps(body,ensure_ascii=False).encode()
            try:
                self.send_response(status);self.send_header('Content-Type','application/json; charset=utf-8')
                self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
            except (BrokenPipeError,ConnectionResetError):pass
        def dispatch(self):
            try:
                ip=ipaddress.ip_address(self.client_address[0])
                if ip not in ipaddress.ip_network('192.168.64.0/24'):return self.reply(403,{'reason':'private_demo_network_only'})
                if self.command=='GET' and self.path in ('/health/live','/health/ready'):
                    health=adapter.cached_health()
                    return self.reply(200 if health.get('ready') else 503,health)
                if not hmac.compare_digest(self.headers.get('Authorization',''),'Bearer '+key):return self.reply(401,{'reason':'invalid_credentials'})
                if self.command=='GET' and self.path=='/demo/snapshot':return self.reply(200,adapter.snapshot())
                if self.command=='GET' and self.path.startswith('/vms/by-request/'):
                    return self.reply(200,adapter.lookup(str(UUID(self.path.rsplit('/',1)[1]))))
                if self.command=='POST' and self.path=='/demo/cleanup':
                    if self.client_address[0]!=BIND:return self.reply(403,{'reason':'cleanup_from_mac_only'})
                    return self.reply(200,adapter.cleanup())
                if self.command=='POST' and self.path=='/vms':
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<size<=65536:return self.reply(413,{'reason':'invalid_body_length'})
                    result=adapter.submit(json.loads(self.rfile.read(size)))
                    return self.reply(202,result.get('object') or {'backend':'utm','running':False})
                return self.reply(404,{'reason':'not_found'})
            except ValueError as error:return self.reply(409,{'reason':str(error)[:200]})
            except Exception as error:
                adapter.event('ADAPTER_ERROR',detail=str(error)[:800]);return self.reply(503,{'reason':'utm_unavailable'})
        do_GET=dispatch
        do_POST=dispatch
    server=ThreadingHTTPServer((BIND,PORT),Handler)
    print(f'UTM adapter: http://{BIND}:{PORT}. Keep this terminal open.',flush=True)
    try:server.serve_forever()
    except KeyboardInterrupt:print('Adapter stopped. Demo VMs, if any, are recorded for cleanup.',flush=True)
    finally:stopping.set();server.server_close();guard.close()

if __name__=='__main__':
    try:serve()
    except Exception as error:raise SystemExit(str(error))
