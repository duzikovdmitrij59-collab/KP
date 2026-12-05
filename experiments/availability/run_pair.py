import argparse
import copy
import fcntl
import hashlib
import hmac
import io
import ipaddress
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import urlsplit,parse_qs
from urllib.request import Request,build_opener,ProxyHandler
from uuid import UUID,uuid4
import zipfile

from utm_base import Adapter,UTM,STATE,TEMPLATE,ORIGINALS,BIND,PORT,RESOURCE,atomic,bundle_uuid,now
from analyze_pair import read_measurement,comparison
from host_metrics import HostSampler
from evidence_review import interval_evidence,phase_evidence_ok,review_previous,check_recovery_host,POLICY

HERE = Path(__file__).resolve().parent
API = f'http://{BIND}:{PORT}'
SD = 'http://192.168.64.4:8800'
MANAGER = 'dmitry@192.168.64.4'
REMOTE = 'vm_pattern_swarm34/availability_pair'
PARAMS = {'project_id':'coursework','template_id':'base-vm','vcpu_count':1,
          'cpu_limit_mcpu':1000,'ram_mib':512,'disk_max_gib':4}
RECOVERY_SHA256='e4e00e856e9c703a3c11b98be39aa55ee1e29cabc2ebebdf8d1936a7b073c108'


def check(condition,message):
    if not condition:raise RuntimeError(message)


def request(base,path,body=None,token=None,timeout=20):
    headers = {'Content-Type':'application/json'}
    if token:headers['Authorization'] = 'Bearer '+token
    req = Request(base+path,data=None if body is None else json.dumps(body).encode(),headers=headers)
    try:response = build_opener(ProxyHandler({})).open(req,timeout=timeout)
    except HTTPError as error:response = error
    with response:return response.code,json.load(response)


def ssh_options():
    saved = STATE/'ssh-socket.txt'
    path = Path(saved.read_text().strip()) if saved.exists() else None
    valid = path and path.parent.parent==Path('/tmp') and path.parent.is_dir()
    if valid:
        stat = path.parent.stat()
        valid = stat.st_uid==os.getuid() and stat.st_mode & 0o077==0
    if not valid:
        path = Path(tempfile.mkdtemp(prefix='cw-avail-',dir='/tmp'))/'ssh.sock'
        saved.write_text(str(path));saved.chmod(0o600)
    return ['-o','ConnectTimeout=10','-o','ControlMaster=auto','-o','ControlPersist=1200',
            '-o','ControlPath='+str(path)]


def ssh(command,tty=False,capture=False):
    args = ['ssh',*ssh_options(),'-o','ServerAliveInterval=15','-o','ServerAliveCountMax=3']
    if tty:args += ['-t']
    result = subprocess.run([*args,MANAGER,command],check=True,text=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout if capture else None


def scp(*args):
    subprocess.run(['scp','-q',*ssh_options(),*map(str,args)],check=True)


def remote(action):
    check(action in ('setup','protected','pause','restore','reset'),'Unknown remote action')
    print('mgr01: '+action+'. Если появится [sudo] password, введите пароль dmitry.',flush=True)
    ssh('cd "$HOME/'+REMOTE+'" && python3 remote_manager.py '+action,tty=True)


def download_remote(name,destination):
    check(re.fullmatch(r'[a-z_]+\.json',name),'Invalid evidence name')
    scp(MANAGER+':'+REMOTE+'/results/'+name,destination)
    return json.loads(Path(destination).read_text())


def sleep_until(seconds):
    until = time.monotonic()+seconds
    while True:
        left = until-time.monotonic()
        if left<=0:return
        time.sleep(min(1,left))


def preflight(utm,cleanup=False):
    check(platform.system()=='Darwin','Этот скрипт запускается в терминале macOS.')
    check(Path('/Applications/UTM.app/Contents/MacOS/utmctl').is_file(),'Не найдено приложение UTM.')
    check(shutil.which('ssh') and shutil.which('scp'),'Нужны штатные SSH и SCP macOS.')
    # The network must be exactly the shared UTM network already used by the stand.
    probe = socket.socket()
    try:probe.bind((BIND,PORT))
    except OSError as error:raise RuntimeError('Порт 8110 занят или сеть 192.168.64.1 недоступна.') from error
    finally:probe.close()
    if cleanup:return
    inventory = utm.inventory()
    by_id = {v['id']:v for v in inventory}
    check(ORIGINALS <= set(by_id),'Изменились UUID исходных ВМ.')
    check(all(by_id[v]['status']=='started' for v in ORIGINALS-{TEMPLATE}),
          'Запустите Windows, mgr01, wrk01 и wrk02. cw-template оставьте выключенной.')
    check(not any(v['name'].startswith('cw-demo-') for v in inventory),
          'Осталась демонстрационная ВМ. Сначала завершите её прежнюю очистку.')
    saved = STATE/'template-path.txt'
    old = Path.home()/'Library/Application Support/CourseworkUTMDemo/template-path.txt'
    if not saved.exists() and old.is_file():shutil.copy2(old,saved)
    try:utm.bundle(TEMPLATE)
    except RuntimeError:
        print('В UTM: cw-template → Показать в Finder.',flush=True)
        tokens = shlex.split(input('Перетащите cw-template.utm сюда и нажмите Enter: ').strip())
        check(len(tokens)==1,'Нужен один файл .utm.')
        path = Path(tokens[0]).expanduser().resolve()
        check(bundle_uuid(path)==TEMPLATE,'Это другая ВМ.')
        saved.write_text(str(path));saved.chmod(0o600)
    with (utm.bundle(TEMPLATE)/'config.plist').open('rb') as handle:config=plistlib.load(handle)
    check(len(config.get('Network',[]))==1,'В cw-template нужен один сетевой адаптер. Покажите его настройки UTM.')
    status,data = request(SD,'/health/ready')
    check(status==200 and data.get('ready') is True,'СД пока не готов: проверьте запуск стенда.')
    return inventory


class Session:
    def __init__(self,adapter,report_dir,session_id,sv_key):
        self.adapter = adapter
        self.folder = report_dir
        self.id = session_id
        self.sv_key = sv_key
        self.token = secrets.token_hex(24)
        self.lock = threading.RLock()
        self.connected = threading.Event()
        self.creation_open = False
        self.phase = {'state':'waiting'}
        self.issued_phases = {}
        self.guests = {}
        self.windows_zip = self.make_windows_zip()

    def make_windows_zip(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer,'w',zipfile.ZIP_DEFLATED) as out:
            for path in sorted((HERE/'windows').rglob('*')):
                if path.is_file() and 'tests' not in path.relative_to(HERE/'windows').parts:
                    out.write(path,'windows/'+str(path.relative_to(HERE/'windows')))
            out.writestr('windows/connection.json',json.dumps({'api':API,'session':self.id,'token':self.token}))
        return buffer.getvalue()

    def new_guest(self,op):
        with self.lock:
            self.guests[op] = {'token':secrets.token_hex(20),'control':'WAIT',
                'connected':False,'loaded':False,'stopped':False,'samples':[]}

    def guest_event(self,op,stage,**data):
        with self.lock:
            row={'at_utc':now(),'operation_id':op,'stage':stage,**data}
            with (self.folder/'guest_bootstrap.jsonl').open('a') as out:
                out.write(json.dumps(row,ensure_ascii=False)+'\n')

    def guest_by_token(self,token):
        with self.lock:
            for op,guest in self.guests.items():
                if hmac.compare_digest(token,guest['token']):return op
        raise PermissionError('Invalid guest')

    def guest_action(self,token,op,action,query):
        with self.lock:
            guest = self.guests.get(op)
            if not guest or not hmac.compare_digest(token,guest['token']):raise PermissionError('Invalid guest')
            if action!='beat' and action!='control':self.guest_event(op,action)
            if action=='agent.sh':
                script = (HERE/'guest_load.sh').read_text()
                for a,b in {'__API__':API,'__TOKEN__':token,'__OP__':op}.items():script = script.replace(a,b)
                return script
            if action=='control':return guest['control']
            if action in ('connected','loaded','stopped'):
                guest[action] = True
                guest[action+'_monotonic'] = time.monotonic()
                return 'OK'
            if action=='beat':
                cpu = query['cpu'][0].split(',')
                if len(cpu)!=2:raise ValueError('Invalid CPU counters')
                total,idle = map(int,cpu)
                available = int(query['available_kib'][0]);memory = int(query['bytes'][0])
                if not 0<=idle<=total or available<0 or memory!=192*1024**2:raise ValueError('Invalid load evidence')
                samples = guest['samples']
                row = {'operation_id':op,'epoch':time.time(),'monotonic':time.monotonic(),
                       'cpu_total':total,'cpu_idle':idle,'available_kib':available,'memory_file_bytes':memory}
                if samples:
                    previous = samples[-1];delta = total-previous['cpu_total']
                    idle_delta = idle-previous['cpu_idle']
                    if delta>0 and 0<=idle_delta<=delta:row['cpu_busy_percent'] = 100*(delta-idle_delta)/delta
                samples.append(row)
                with (self.folder/'guest_metrics.jsonl').open('a') as out:out.write(json.dumps(row)+'\n')
                return guest['control']
            raise ValueError('Invalid guest action')

    def guest_connected(self,op):
        with self.lock:return self.guests[op]['connected']

    def loaded(self,ops):
        with self.lock:
            return all(self.guests[o]['loaded'] and not self.guests[o]['stopped'] and
                       len(self.guests[o]['samples'])>=3 and
                       time.monotonic()-self.guests[o]['samples'][-1]['monotonic']<=10 for o in ops)

    def control(self,ops,value):
        with self.lock:
            for op in ops:self.guests[op]['control'] = value

    def control_all(self,value):
        with self.lock:
            for guest in self.guests.values():guest['control'] = value

    def allow_creation(self,value):
        with self.lock:self.creation_open = value

    def wait_end_samples(self,ops,end,timeout=30):
        if not ops:return False
        until=time.monotonic()+timeout
        while True:
            with self.lock:
                guests=[self.guests[op] for op in ops]
                if all(g['samples'] and g['samples'][-1]['monotonic']>=end for g in guests):return True
                if any(g['stopped'] for g in guests):return False
            left=until-time.monotonic()
            if left<=0:return False
            time.sleep(min(.25,left))

    def evidence(self,ops,start,end):
        output = []
        with self.lock:
            for op in ops:
                guest = copy.deepcopy(self.guests[op])
                samples = guest['samples']
                left = [r for r in samples if r['monotonic']<=start]
                middle = [r for r in samples if start<r['monotonic']<end]
                right = [r for r in samples if r['monotonic']>=end]
                selected = (left[-1:] + middle + right[:1])
                times = [start]+[r['monotonic'] for r in selected if start<r['monotonic']<end]+[end]
                busy = [r['cpu_busy_percent'] for r in selected if r.get('cpu_busy_percent') is not None]
                coverage = bool(left and right and len(selected)>=5 and
                    max(b-a for a,b in zip(times,times[1:]))<=12 and busy and sum(busy)/len(busy)>=70)
                output.append({'operation_id':op,'loaded_memory_bytes':192*1024**2,
                    'heartbeat_count':len(selected),'max_gap_seconds':max(b-a for a,b in zip(times,times[1:])),
                    'mean_guest_cpu_percent':sum(busy)/len(busy) if busy else None,
                    'load_coverage_valid':coverage})
        return output

    def phase_view(self):
        with self.lock:return copy.deepcopy({k:v for k,v in self.phase.items() if k in ('state','id','condition','error','released_at_utc')})

    def client_event(self,kind,**data):
        with self.lock:
            row={'at_utc':now(),'monotonic':time.monotonic(),'event':kind,**data}
            with (self.folder/'client_events.jsonl').open('a') as out:out.write(json.dumps(row,ensure_ascii=False)+'\n')

    def issue_phase(self,condition):
        check(condition in ('without_pattern','protected'),'Invalid phase condition')
        run_id=condition+'_'+self.id
        with self.lock:
            check(run_id not in self.issued_phases,'Phase was already issued')
            self.issued_phases[run_id]=condition
            self.phase={'state':'prepare','id':run_id,'condition':condition}
        self.client_event('EDITOR_PREPARATION_REQUESTED',run_id=run_id)
        return run_id

    def accept_prepared(self,run_id,data):
        with self.lock:
            check(self.phase.get('id')==run_id and (self.phase.get('state')=='prepare' or self.phase.get('prepared')==data),'Unknown preparation phase')
            check(data.get('run_id')==run_id and data.get('condition')==self.phase['condition'],'Preparation identity mismatch')
            check(data.get('protocol')=='vscode-open-edit-save-v2' and
                data.get('probes')==12 and data.get('period_ms')==5000 and
                data.get('deadline_ms')==2000 and data.get('warmup_operations')==2 and
                data.get('preparation_scope')=='before additional VM load' and
                isinstance(data.get('editor_version'),str),'Invalid editor preparation')
            self.phase['prepared']=data
        atomic(self.folder/(run_id+'_prepared.json'),data)
        self.client_event('EDITOR_PREPARED',run_id=run_id,editor_version=data['editor_version'])

    def accept_client_error(self,run_id,data):
        with self.lock:
            check(run_id in self.issued_phases,'Unknown phase')
            error=str(data.get('error','Windows controller stopped'))[:1000]
            if self.phase.get('id')==run_id:self.phase['client_error']=error
        self.client_event('WINDOWS_ERROR',run_id=run_id,detail=error)

    def accept_observed(self,run_id,data):
        # This small receipt closes the load window before slow log collection.
        with self.lock:
            check(self.phase.get('id')==run_id and self.phase.get('state') in ('ready','collecting'),
                  'Observation belongs to an inactive measurement')
            check(data.get('run_id')==run_id and data.get('condition')==self.phase['condition'] and
                  data.get('protocol')=='vscode-open-edit-save-v2','Observation identity mismatch')
            ready=data.get('ready',{});done=data.get('done',{})
            check(ready.get('run_id')==run_id and ready.get('condition')==self.phase['condition'] and
                  ready.get('protocol')=='vscode-open-edit-save-v2' and
                  ready.get('probes')==12 and ready.get('period_ms')==5000 and ready.get('deadline_ms')==2000 and
                  ready.get('editor_version')==self.phase['prepared']['editor_version'] and
                  done.get('run_id')==run_id and done.get('recorded_probes')==12,
                  'Observation did not confirm the planned measurement')
            check(all(isinstance(data.get(key),str) and re.fullmatch(r'[a-f0-9]{64}',data[key])
                      for key in ('ready_sha256','done_sha256')),'Invalid observation evidence hashes')
            if self.phase.get('observation') is not None:
                check(self.phase['observation']==data,'Conflicting observation receipt')
                return
            received=time.monotonic()
            self.phase.update(observation=data,observation_at=received)
        atomic(self.folder/(run_id+'_observed.json'),{'received_at_utc':now(),
            'received_at_monotonic':received,'observation':data})
        self.client_event('WINDOWS_OBSERVATION_FINISHED',run_id=run_id)

    def prepare_phase(self,condition):
        self.issue_phase(condition)
        print('\nПодготовка VS Code перед созданием дополнительных ВМ. Дождитесь сигнала измерителя…',flush=True)
        until=time.monotonic()+240
        while time.monotonic()<until:
            with self.lock:phase=dict(self.phase)
            if phase.get('client_error'):raise RuntimeError('Windows: '+phase['client_error'])
            if phase.get('prepared'):
                print('VS Code готов; две пробные операции выполнены. Подготавливается нагрузка.',flush=True)
                return
            if 'result_at' in phase:raise RuntimeError('Windows сохранила диагностику до готовности расширения: '+str(phase.get('result_error')))
            time.sleep(.5)
        raise RuntimeError('Расширение VS Code не подтвердило готовность до создания ВМ. См. диагностику Windows.')

    def accept_result(self,run_id,raw):
        with self.lock:
            check(run_id in self.issued_phases,'Archive belongs to an unknown phase')
            condition = self.issued_phases[run_id]
            current=self.phase.get('id')==run_id
            late=not(current and self.phase.get('state') in ('ready','collecting'))
        # Always retain a diagnostic archive, including a failed measurement.
        destination = self.folder/(run_id+'.zip')
        if destination.exists():
            check(hashlib.sha256(destination.read_bytes()).digest()==hashlib.sha256(raw).digest(),'Conflicting second upload')
            return
        temporary=destination.with_suffix('.upload')
        temporary.write_bytes(raw);temporary.replace(destination)
        try:
            measurement = read_measurement(raw,condition,run_id)
            with self.lock:observed=self.phase.get('observation') if self.phase.get('id')==run_id else None
            if observed:
                check(all(measurement['observation'][key]==observed[key] for key in ('ready_sha256','done_sha256')),
                      'Archive conflicts with the earlier observation receipt')
            error = None
        except Exception as problem:
            measurement = None;error = str(problem)[:500]
        with self.lock:
            current=self.phase.get('id')==run_id
            late=not(current and self.phase.get('state') in ('ready','collecting'))
            if current:
                self.phase['measurement'] = measurement if not late else None
                self.phase['result_error'] = error or ('Archive arrived outside the measurement phase' if late else None)
                self.phase['result_at'] = time.monotonic()
                self.phase['archive'] = destination.name
        self.client_event('WINDOWS_ARCHIVE_SAVED',run_id=run_id,bytes=len(raw),late=late,validation_error=error)

    def measure(self,condition,ops,release_load=None):
        with self.lock:run_id = self.phase.get('id')
        start = time.monotonic()
        with self.lock:
            check(self.phase.get('id')==run_id and self.phase.get('condition')==condition and self.phase.get('prepared'),'Editor must be prepared before loading the stand')
            self.phase.update(state='ready',released_at_utc=now())
        self.client_event('MEASUREMENT_RELEASED',run_id=run_id)
        print('\nЗамер VS Code: '+condition+'. 12 операций за 60 секунд. Не трогайте тестовое окно.',flush=True)
        until = time.monotonic()+210
        while time.monotonic()<until:
            with self.lock:phase = dict(self.phase)
            if 'observation_at' in phase or 'result_at' in phase or phase.get('client_error'):break
            time.sleep(.5)
        else:raise RuntimeError('Windows не подтвердила завершение 12 операций. Сохранена диагностика.')
        end = phase.get('observation_at',time.monotonic())
        observed='observation_at' in phase
        # One more heartbeat brackets the receipt; packaging is outside this window.
        self.wait_end_samples(ops,end)
        evidence = self.evidence(ops,start,end)
        with self.lock:
            interval_values=[{'operation_id':op,**interval_evidence(copy.deepcopy(self.guests[op]['samples']),start,end)} for op in ops]
        self.control(ops,'STOP')
        stopped=False
        until=time.monotonic()+30
        while time.monotonic()<until:
            with self.lock:stopped=all(self.guests[op]['stopped'] for op in ops)
            if stopped:break
            time.sleep(.25)
        if release_load is not None:
            release_load()
        with self.lock:
            self.phase.update(state='collecting',load_stop_confirmed=stopped)
        self.client_event('LOAD_STOPPED_FOR_COLLECTION',run_id=run_id,confirmed=stopped)
        print('Окно наблюдения закрыто. Нагрузка снята; Windows собирает архив журналов.',flush=True)
        until=time.monotonic()+300
        while time.monotonic()<until:
            with self.lock:phase=dict(self.phase)
            if 'result_at' in phase:break
            time.sleep(.5)
        else:raise RuntimeError('Замер завершён, но архив Windows не получен после снятия нагрузки. См. локальный архив Windows.')
        result = {'id':run_id,'condition':condition,'archive':phase['archive'],
                  'load_window_start_monotonic':start,'load_window_end_monotonic':end,
                  'observation_confirmed':observed,'load_stop_confirmed':stopped,
                  'archive_received_monotonic':phase['result_at'],
                  'load_policy':POLICY,'interval_load_evidence':interval_values,
                  'interval_load_valid':observed and bool(ops) and all(x['interval_evidence_valid'] for x in interval_values),
                  'load_evidence':evidence,'measurement_error':phase.get('result_error')}
        if phase.get('measurement'):
            result['vscode'] = {k:v for k,v in phase['measurement'].items() if k not in ('rows','system','observation')}
            value = result['vscode']
            p95=str(value['p95_ms'])+' мс' if value['p95_ms'] is not None else 'нет завершённых операций'
            print('VS Code: за 2 секунды '+str(value['within_2s'])+'/12; p95: '+p95+'.',flush=True)
        else:print('Получен диагностический архив: '+str(phase.get('result_error')),flush=True)
        result['load_valid'] = observed and len(evidence)==len(ops) and all(v['load_coverage_valid'] for v in evidence)
        if not result['load_valid']:
            print('Прежняя проверка частоты телеметрии не пройдена. Интервальные счётчики и исходные данные сохранены; второй режим всё равно будет собран.',flush=True)
        return result


def allowed_peer(value):
    return ipaddress.ip_address(value) in ipaddress.ip_network('192.168.64.0/24')


def server_for(session,address=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def reply(self,status,body,mime='application/json; charset=utf-8'):
            raw = body if isinstance(body,bytes) else (json.dumps(body,ensure_ascii=False).encode() if mime.startswith('application/json') else str(body).encode())
            try:
                self.send_response(status);self.send_header('Content-Type',mime)
                self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(raw)))
                self.end_headers();self.wfile.write(raw)
            except (BrokenPipeError,ConnectionResetError):pass
        def body(self,limit):
            size = int(self.headers.get('Content-Length','0'))
            if not 0<size<=limit:raise ValueError('Invalid message size')
            self.connection.settimeout(30)
            raw = self.rfile.read(size)
            if len(raw)!=size:raise ValueError('Incomplete message')
            return raw
        def authorized(self,token):
            return hmac.compare_digest(self.headers.get('Authorization',''),'Bearer '+token)
        def dispatch(self):
            try:
                if not allowed_peer(self.client_address[0]):
                    return self.reply(403,{'reason':'private_network_only'})
                uri = urlsplit(self.path);path = uri.path
                if self.command=='GET' and path in ('/health/live','/health/ready'):
                    health = session.adapter.cached_health()
                    return self.reply(200 if health.get('ready') else 503,health)
                if self.command=='GET' and path=='/windows/'+session.token+'.zip':
                    return self.reply(200,session.windows_zip,'application/zip')
                parts = path.strip('/').split('/')
                if self.command=='GET' and len(parts)==2 and parts[0]=='b':
                    op=session.guest_by_token(parts[1])
                    return self.reply(200,session.guest_action(parts[1],op,'agent.sh',{}),'text/plain; charset=utf-8')
                if self.command=='GET' and len(parts)==4 and parts[0]=='guest':
                    answer = session.guest_action(parts[1],str(UUID(parts[2])),parts[3],parse_qs(uri.query))
                    return self.reply(200,answer,'text/plain; charset=utf-8')
                if path.startswith('/client/'):
                    if not self.authorized(session.token):return self.reply(401,{'reason':'invalid_client'})
                    if path=='/client/phase' and self.command=='GET':
                        session.client_event('WINDOWS_POLL',state=session.phase_view()['state'])
                        return self.reply(200,session.phase_view())
                    if path=='/client/connect' and self.command=='POST':
                        json.loads(self.body(4096));session.connected.set()
                        return self.reply(200,{'connected':True})
                    if len(parts)==3 and parts[:2]==['client','result'] and self.command=='POST':
                        session.accept_result(parts[2],self.body(8*1024**2))
                        return self.reply(200,{'saved':True})
                    if len(parts)==3 and parts[:2]==['client','prepared'] and self.command=='POST':
                        session.accept_prepared(parts[2],json.loads(self.body(65536)))
                        return self.reply(200,{'prepared':True})
                    if len(parts)==3 and parts[:2]==['client','observed'] and self.command=='POST':
                        session.accept_observed(parts[2],json.loads(self.body(65536)))
                        return self.reply(200,{'observed':True})
                    if len(parts)==3 and parts[:2]==['client','error'] and self.command=='POST':
                        session.accept_client_error(parts[2],json.loads(self.body(65536)))
                        return self.reply(200,{'saved':True})
                    return self.reply(404,{'reason':'unknown_client_action'})
                if not self.authorized(session.sv_key):return self.reply(401,{'reason':'invalid_sv_credential'})
                if path=='/demo/snapshot' and self.command=='GET':return self.reply(200,session.adapter.snapshot())
                if path.startswith('/vms/by-request/') and self.command=='GET':
                    return self.reply(200,session.adapter.lookup(str(UUID(path.rsplit('/',1)[1]))))
                if path=='/vms' and self.command=='POST':
                    message = json.loads(self.body(65536))
                    with session.lock:
                        if not session.creation_open:return self.reply(409,{'reason':'experiment_phase_closed'})
                        result = session.adapter.submit(message)
                    return self.reply(202,result.get('object') or {'backend':'utm','running':False})
                return self.reply(404,{'reason':'not_found'})
            except PermissionError:return self.reply(401,{'reason':'invalid_guest'})
            except (ValueError,KeyError,RuntimeError) as error:return self.reply(409,{'reason':str(error)[:300]})
            except Exception:return self.reply(503,{'reason':'experiment_unavailable'})
        do_GET = dispatch
        do_POST = dispatch
    server=ThreadingHTTPServer(address or (BIND,PORT),Handler)
    server.daemon_threads=False
    server.block_on_close=True
    return server


def wait_running(adapter,ops,timeout=200):
    until = time.monotonic()+timeout
    while time.monotonic()<until:
        with adapter.lock:
            rows = [copy.deepcopy(adapter.records.get(op,{})) for op in ops]
        if all(r.get('state')=='running' for r in rows):return rows
        errors = [r for r in rows if r.get('error')]
        if errors:raise RuntimeError('UTM: '+errors[0]['error'])
        time.sleep(1)
    raise RuntimeError('UTM не подтвердил запуск ВМ вовремя.')


class GuestConnectionError(RuntimeError):
    def __init__(self,row):
        self.row=row
        super().__init__('Гость '+row['name']+' не подтвердил запуск агента.')


def connect_guest(session,row):
    op=row['operation_id'];session.new_guest(op)
    session.guest_event(op,'waiting_for_boot',vm_id=row['vm_id'])
    print('Подготовка гостя '+row['name']+'…',flush=True)
    sleep_until(35)
    token=session.guests[op]['token'];url=API+'/b/'+token
    command="(n=$(ls /sys/class/net | grep -v '^lo$' | head -n 1); ip link set \"$n\" up; udhcpc -n -q -i \"$n\" -t 5 -T 3; wget -T 15 -O /tmp/cw-agent.sh '"+url+"' && sh /tmp/cw-agent.sh) >/tmp/cw-agent.log 2>&1 &"
    for attempt in range(2):
        if session.guest_connected(op):break
        stage='bootstrap' if attempt==0 else 'bootstrap-retry'
        if attempt:
            print('Агент не ответил. Повторяется ввод в ту же ВМ; новая копия не создаётся.',flush=True)
        session.guest_event(op,'sending_console_command',attempt=attempt+1,
            command_sha256=hashlib.sha256(command.encode()).hexdigest(),input_mode='pc-at-scan-codes')
        session.adapter.utm.call(stage,row['vm_id'],row['name'],row['note'],command,timeout=65)
        session.guest_event(op,'console_command_sent',attempt=attempt+1)
        until=time.monotonic()+40
        while not session.guest_connected(op) and time.monotonic()<until:time.sleep(1)
        if session.guest_connected(op):break
    else:
        session.guest_event(op,'connection_timeout')
        raise GuestConnectionError(row)
    print('Гость подключился. Нагрузка пока ожидает общего старта.',flush=True)


def hold_guest_for_diagnostics(error):
    print('\nДля диагностики оставлена ВМ: '+error.row['name'],flush=True)
    print('Открой её окно в UTM. Если нужен вход: Alt+F2, затем root без пароля.',flush=True)
    print('Выполни внутри Alpine:\ncat /tmp/cw-agent.log\nip addr\nip route',flush=True)
    print('Сделай снимок консоли. До нажатия Enter здесь копия не удаляется.',flush=True)
    if sys.stdin.isatty():
        input('После снимка нажми Enter в этом терминале Mac для очистки: ')
    else:print('Интерактивного терминала нет; выполняется обычная очистка.',flush=True)


def bootstrap(session,rows):
    for row in rows:
        if row['operation_id'] not in session.guests:connect_guest(session,row)
    ops = [r['operation_id'] for r in rows]
    session.control(ops,'RUN')
    until = time.monotonic()+45
    while not session.loaded(ops):
        if time.monotonic()>until:raise RuntimeError('Нагрузка не подтверждена во всех гостях. Замер не начат.')
        time.sleep(1)
    print('Нагрузка подтверждена: '+str(len(ops))+' ВМ, по 192 МиБ памяти и вычислительный цикл.',flush=True)
    return ops


def clean_owned(adapter,session):
    session.allow_creation(False)
    session.control_all('STOP')
    until = time.monotonic()+210
    while adapter.inflight:
        if time.monotonic()>until:raise RuntimeError('Создание ВМ ещё выполняется. Учёт оставлен для Cleanup-Pair.')
        time.sleep(1)
    # Prevent a background reconciliation from starting a VM during deletion.
    with adapter.lock:result = adapter.cleanup()
    print('Удалено временных ВМ: '+str(len(result['deleted'])),flush=True)
    inventory = adapter.utm.inventory()
    check(not any(v['name'].startswith('cw-demo-') for v in inventory),'Остались демонстрационные ВМ. Учёт не сброшен.')
    return result


def verify_inventory(adapter,initial,expected):
    before = {v['id']:(v['name'],v['status']) for v in initial}
    after = {v['id']:(v['name'],v['status']) for v in adapter.utm.inventory()}
    check(set(after)-set(before)==set(expected),'Число новых ВМ не соответствует заявкам.')
    check(all(after.get(k)==v for k,v in before.items()),'Состояние исходной ВМ изменилось.')


def collect_public_remote(folder):
    allowed = ('original_ledger.json','protected_admission.json','before_cleanup.json','restored_ledger.json')
    code = 'import json;from pathlib import Path;print(json.dumps([n for n in '+repr(allowed)+' if Path(n).is_file()]))'
    raw = ssh('cd "$HOME/'+REMOTE+'/results" && python3 -c '+shlex.quote(code),capture=True)
    present = json.loads(raw)
    check(isinstance(present,list) and len(set(present))==len(present) and
          all(isinstance(n,str) and n in allowed for n in present),'Invalid remote evidence list')
    record = {'collected':[],'not_created_or_renamed':[n for n in allowed if n not in present],
              'transfer_errors':[]}
    for name in present:
        try:
            download_remote(name,folder/name)
            record['collected'].append(name)
        except subprocess.CalledProcessError as error:
            record['transfer_errors'].append({'file':name,'returncode':error.returncode})
    atomic(folder/'collection.json',record)
    if record['transfer_errors']:raise RuntimeError('Не все существующие протоколы удалось скачать: см. collection.json')


def verify_ledger(snapshot,operation_id,vm_id):
    check({b['scope'] for b in snapshot['budgets']}=={'server','project:coursework'},'Не получены оба бюджета СР.')
    row = next((r for r in snapshot['requests'] if str(r['id'])==operation_id),None)
    check(row and row['state']=='completed' and str(row['object_id']).upper()==vm_id,
          'СР не подтвердил выполнение именно допущенной заявки.')
    for budget in snapshot['budgets']:
        check(budget['allocated']==RESOURCE and not any(budget['reserved'].values()),
              'СР не перенёс резерв в учёт ровно одной созданной ВМ.')


def redact_secrets(folder,values):
    for path in folder.rglob('*'):
        if path.is_file() and path.suffix in ('.json','.jsonl','.txt','.md','.html','.svg','.csv'):
            text = path.read_text()
            for value in values:
                if value:text = text.replace(value,'[private]')
            path.write_text(text)


def archive_report(folder):
    destination = Path.home()/'Desktop'/('vscode_availability_'+folder.name+'.zip')
    with zipfile.ZipFile(destination,'w',zipfile.ZIP_DEFLATED) as out:
        for path in sorted(folder.rglob('*')):
            if path.is_file():out.write(path,str(path.relative_to(folder)))
    print('\nАрхив результатов на рабочем столе:\n'+str(destination),flush=True)
    return destination


def create_report(folder,report):
    from report_view import write_report
    write_report(folder,report)


def start(cleanup=False,continue_protected=False):
    STATE.mkdir(parents=True,exist_ok=True);STATE.chmod(0o700)
    lock = (STATE/'experiment.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    utm = UTM();initial = preflight(utm,cleanup)
    active = STATE/'active.json'
    if cleanup:
        check(active.exists(),'Нет незавершённого опыта для очистки.')
        saved = json.loads(active.read_text())
        session_id = saved['id'];folder = Path(saved['folder'])
        check(folder.parent==STATE/'reports' and re.fullmatch(r'[0-9]{8}_[0-9]{6}_[a-f0-9]{8}',session_id),'Invalid saved session')
        report = json.loads((folder/'experiment.json').read_text())
    else:
        check(not active.exists(),'Остался незавершённый опыт. Запустите Cleanup-Pair.command.')
        session_id = time.strftime('%Y%m%d_%H%M%S',time.gmtime())+'_'+uuid4().hex[:8]
        folder = STATE/'reports'/session_id;folder.mkdir(parents=True)
        report = {'protocol':'cw-vscode-availability-pair-v2','id':session_id,
            'started_at_utc':now(),'pilot_only':True,'phases':[],
            'fixed_plan':{'requests_each':5,'vm':RESOURCE,'guest_memory_bytes':192*1024**2,
                'guest_cpu':'continuous sha256sum of 192 MiB urandom-filled tmpfs file',
                'vscode_probes_each':12,'period_ms':5000,'deadline_ms':2000,
                'editor_preparation':'two verified warmups before creating additional VMs',
                'guest_load_safety_timeout_seconds':300,
                'order':['without_pattern','protected']},'initial_inventory':initial}
        if continue_protected:
            previous=review_previous(HERE/'recovery_source.zip',folder,RECOVERY_SHA256)
            report['phases']=[previous['phase']]
            report['recovery']=previous['recovery']
            report['comparison_design']='exploratory comparison of separate runs; baseline quality reviewed after collection'
        atomic(folder/'experiment.json',report)
    adapter = Adapter(state=STATE/'adapters'/session_id,utm=utm)
    if not cleanup:
        check(not any(r['state']!='deleted' for r in adapter.records.values()),'Адаптер хранит незавершённые операции. Сначала Cleanup-Pair.')
        adapter.ready()
        atomic(folder/'preflight.json',adapter.cached_health())
        ssh('mkdir -p "$HOME/'+REMOTE+'"')
        ssh('test ! -e "$HOME/'+REMOTE+'/results/original_sv.json" && test ! -e "$HOME/'+REMOTE+'/results/original_ledger.json"')
        scp(*(HERE/name for name in ('remote_driver.py','remote_manager.py','sv_utm.py')),MANAGER+':'+REMOTE+'/')
        scp(MANAGER+':vm_pattern_swarm34/secrets/sv_key',STATE/'sv_key')
        (STATE/'sv_key').chmod(0o600)
    sv_key = (STATE/'sv_key').read_text().strip()
    check(len(sv_key)>=24,'Служебный ключ не найден.')
    session = Session(adapter,folder,session_id,sv_key)
    server = server_for(session)
    stop = threading.Event()
    threading.Thread(target=server.serve_forever,daemon=True).start()
    def refresh():
        while not stop.wait(2):adapter.refresh()
    threading.Thread(target=refresh,daemon=True).start()
    sampler = None
    cleanup_error = None
    worker_paused = False
    try:
        if cleanup:
            if report.get('remote_setup_attempted'):remote('pause')
            clean_owned(adapter,session)
            if report.get('remote_setup_attempted'):remote('restore')
            report['cleanup_recovered_at_utc'] = now();report['cleanup_complete'] = True
            report.pop('cleanup_error',None);active.unlink()
            return
        sampler = HostSampler(folder/'host_metrics.jsonl');sampler.thread.start()
        for label,name in [('mac_model','hw.model'),('host_ram_bytes','hw.memsize'),('host_cpus','hw.logicalcpu')]:
            report[label] = subprocess.check_output(['/usr/sbin/sysctl','-n',name],text=True).strip()
        if continue_protected:check_recovery_host(previous,report)
        atomic(active,{'id':session_id,'folder':str(folder)})
        print('\nВ Windows откройте эту ссылку в браузере:\n'+API+'/windows/'+session.token+'.zip',flush=True)
        print('Распакуйте скачанный ZIP и запустите windows/Start-Comparison.cmd. Это окно Mac оставьте открытым.',flush=True)
        until = time.monotonic()+600
        while not session.connected.wait(1):
            if time.monotonic()>until:raise RuntimeError('Измеритель Windows не подключился за 10 минут.')
        print('Windows подключена. Начинается подготовка опыта.',flush=True)
        report['remote_setup_attempted'] = True;atomic(folder/'experiment.json',report)
        remote('setup')
        report['remote_setup_finished'] = True
        worker_paused = True
        if continue_protected:
            print('\nПродолжение: исходный замер без паттерна 0/12 сохранён. Сейчас выполняется только режим с защитой.',flush=True)
        else:
            session.prepare_phase('without_pattern')
            print('\nБЕЗ ПАТТЕРНА: пять заявок напрямую к адаптеру UTM.',flush=True)
            session.allow_creation(True)
            ops = [];report['baseline_requests'] = []
            for number in range(5):
                op = str(uuid4());message = {'operation_id':op,'params':PARAMS,'resource':RESOURCE}
                code,answer = request(API,'/vms',message,sv_key)
                report['baseline_requests'].append({'message':message,'http_status':code,'response':answer})
                atomic(folder/'experiment.json',report)
                check(code==202,'Базовая заявка не принята адаптером.')
                ops.append(op)
                created=wait_running(adapter,[op])[0]
                print('Создана и запущена ВМ '+str(number+1)+'/5',flush=True)
                connect_guest(session,created)
            rows = wait_running(adapter,ops)
            verify_inventory(adapter,initial,[r['vm_id'] for r in rows])
            atomic(folder/'without_pattern_vms.json',adapter.snapshot())
            ops = bootstrap(session,rows)
            phase = session.measure('without_pattern',ops,release_load=lambda:clean_owned(adapter,session))
            report['phases'].append(phase);atomic(folder/'experiment.json',report)
            clean_owned(adapter,session)
            print('\nПауза 15 секунд перед второй фазой.',flush=True);sleep_until(15)
        print('\nС ПАТТЕРНОМ: пять заявок в СД, квота 1 новая ВМ.',flush=True)
        session.prepare_phase('protected')
        session.allow_creation(True)
        worker_paused = False
        remote('protected')
        admission = download_remote('protected_admission.json',folder/'protected_admission.json')
        accepted = [r for r in admission['requests'] if r['http_status']==202]
        check(len(accepted)==1,'СД должен допустить ровно одну заявку.')
        op = str(UUID(accepted[0]['response']['operation_id']))
        rows = wait_running(adapter,[op])
        check(sum(v['state']!='deleted' for v in adapter.records.values())==1,'В СВ передано больше одной операции.')
        verify_inventory(adapter,initial,[r['vm_id'] for r in rows])
        atomic(folder/'protected_vms.json',adapter.snapshot())
        ops = bootstrap(session,rows)
        phase = session.measure('protected',ops)
        report['phases'].append(phase);atomic(folder/'experiment.json',report)
        remote('pause');worker_paused = True
        ledger = download_remote('before_cleanup.json',folder/'before_cleanup.json')
        verify_ledger(ledger,op,rows[0]['vm_id'])
        report['protected_accounting_valid'] = True
        try:
            check(all(phase_evidence_ok(p) for p in report['phases']),'Интервальные счётчики не подтвердили условия в обоих режимах.')
            report['comparison'] = comparison([read_measurement((folder/p['archive']).read_bytes(),p['condition'],p['id']) for p in report['phases']])
            report['measurements_valid'] = True
            if report.get('recovery'):
                report['comparison']['conclusion']=report['comparison']['conclusion'].replace('В этой паре','В этих измерениях')
                report['comparison']['separate_runs']=True
                report['comparison']['baseline_quality_reviewed_after_collection']=True
            print('\n'+report['comparison']['conclusion'],flush=True)
        except (RuntimeError,ValueError,KeyError) as problem:
            report['comparison_blocked_reason']=str(problem)
            report['measurements_valid']=False
            print('Оба режима собраны. Сопоставление ограничено: '+str(problem),flush=True)
    except (Exception,KeyboardInterrupt) as error:
        report['error'] = 'Остановлено пользователем' if isinstance(error,KeyboardInterrupt) else str(error)
        with session.lock:session.phase = {'state':'failed','error':report['error']}
        print('\nОПЫТ ОСТАНОВЛЕН: '+report['error'],flush=True)
        if isinstance(error,GuestConnectionError):hold_guest_for_diagnostics(error)
    finally:
        if active.exists():
            try:
                with session.lock:
                    if 'error' not in report:session.phase = {'state':'finished'}
                session.control_all('STOP')
                session.allow_creation(False)
                if report.get('remote_setup_attempted') and not worker_paused:remote('pause')
                clean_owned(adapter,session)
                if report.get('remote_setup_attempted'):remote('restore')
                report['cleanup_complete'] = True
                active.unlink()
            except (Exception,KeyboardInterrupt) as problem:
                cleanup_error = 'Очистка прервана пользователем' if isinstance(problem,KeyboardInterrupt) else str(problem)
                report['cleanup_error'] = cleanup_error
                print('Очистка не завершена. Запустите Cleanup-Pair.command из той же папки.',flush=True)
        stop.set()
        if sampler:sampler.stop.set();sampler.thread.join(timeout=10)
        try:
            atomic(folder/'utm_final.json',adapter.snapshot())
            if report.get('remote_setup_attempted'):collect_public_remote(folder)
        except Exception as problem:report['collection_error'] = str(problem)
        if (adapter.state/'events.jsonl').exists():shutil.copy2(adapter.state/'events.jsonl',folder/'utm_events.jsonl')
        report['finished_at_utc'] = now();atomic(folder/'experiment.json',report)
        try:
            sleep_until(5)
            server.shutdown();server.server_close()
            create_report(folder,report)
            redact_secrets(folder,[sv_key,adapter.owner,session.token]+[g['token'] for g in session.guests.values()])
            archive_report(folder)
        finally:
            server.shutdown();server.server_close();lock.close()
    if cleanup_error is not None or report.get('error'):return 1
    print('Опыт завершён. Исходные квоты и исполнитель восстановлены.',flush=True)
    return 0


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument('--cleanup',action='store_true')
    mode.add_argument('--continue-protected',action='store_true')
    args = parser.parse_args()
    try:raise SystemExit(start(args.cleanup,args.continue_protected))
    except KeyboardInterrupt:raise SystemExit('Остановлено. Для восстановления запустите Cleanup-Pair.command.')
    except Exception as error:raise SystemExit('ОШИБКА: '+str(error))
