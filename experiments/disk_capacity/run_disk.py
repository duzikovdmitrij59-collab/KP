import argparse
import fcntl
import hmac
import io
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from uuid import uuid4
import zipfile
import hashlib

from protocol import PROTOCOL, plan, digest, validate_volume, validate_admission, validate_load, summarize_measurement

HERE=Path(__file__).resolve().parent
STATE=Path.home()/'Library/Application Support/CourseworkDiskCapacity'
MANAGER='dmitry@192.168.64.4'
REMOTE='vm_pattern_swarm34/disk_capacity'
BIND='192.168.64.1'
PORT=8120
API=f'http://{BIND}:{PORT}'
CLIENT_REVISION=5
MAX_DIAGNOSTICS=8*1024**2


def atomic(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
    tmp.chmod(0o600);os.replace(tmp,path)


def source_manifest():
    return {str(p.relative_to(HERE)):hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(HERE.rglob('*'))if p.is_file()and (p.suffix in('.py','.js','.ps1','.cmd','.command')or p.name=='package.json')and '__pycache__'not in p.parts}


def ssh_options():
    saved=STATE/'ssh-socket.txt'
    value=Path(saved.read_text())if saved.exists()else None
    if not value or value.parent.parent!=Path('/tmp')or not value.parent.is_dir()or value.parent.stat().st_uid!=os.getuid()or value.parent.stat().st_mode&0o077:
        value=Path(tempfile.mkdtemp(prefix='cw-disk-',dir='/tmp'))/'ssh.sock'
        saved.write_text(str(value));saved.chmod(0o600)
    return ['-o','ConnectTimeout=10','-o','ControlMaster=auto','-o','ControlPersist=1200','-o','ControlPath='+str(value)]


def ssh(command,tty=False):
    subprocess.run(['ssh',*ssh_options(),'-o','ServerAliveInterval=15',*(['-t']if tty else[]),MANAGER,command],check=True)


def scp(*args):
    subprocess.run(['scp','-q',*ssh_options(),*map(str,args)],check=True)


def remote(action,identity):
    if action not in('capture','restore','control','protected','without_pattern')or not re.fullmatch(r'[a-z0-9_]{8,100}',identity):raise ValueError('Invalid remote action')
    print('mgr01: '+action+'. При запросе sudo введи пароль dmitry.',flush=True)
    ssh('cd "$HOME/'+REMOTE+'" && python3 manager_disk.py '+shlex.quote(action)+' '+shlex.quote(identity),tty=True)


def fetch(name,folder):
    if not re.fullmatch(r'[a-z0-9_]+\.json',name):raise ValueError('Invalid evidence filename')
    target=Path(folder)/('sr_'+name)
    scp(MANAGER+':'+REMOTE+'/results/'+name,target)
    return json.loads(target.read_text())


class Session:
    def __init__(self,identity,folder):
        self.id=identity;self.folder=Path(folder);self.token=secrets.token_hex(24)
        self.condition=threading.Condition();self.receipts={};self.system=None;self.error=None;self.finished=None
        self.client_seen=False;self.diagnostics_sha256=None
        self.phase={'state':'waiting','id':'','condition':'','index':0,'error':''}
        self.last_poll=time.monotonic()
        out=io.BytesIO()
        with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED)as z:
            for p in sorted((HERE/'windows').rglob('*')):
                if p.is_file()and 'tests'not in p.parts:z.write(p,'windows/'+str(p.relative_to(HERE/'windows')))
            z.writestr('windows/connection.json',json.dumps({'api':API,'id':identity,'token':self.token,
                'protocol':PROTOCOL,'client_revision':CLIENT_REVISION}))
        self.windows_zip=out.getvalue()

    def set_phase(self,state,**data):
        with self.condition:
            self.phase={'state':state,'id':'','condition':'','index':0,'error':'',**data}
            self.condition.notify_all()

    def view(self):
        with self.condition:
            self.client_seen=True;self.last_poll=time.monotonic()
            return {**self.phase,'session_id':self.id,'protocol':PROTOCOL,'client_revision':CLIENT_REVISION}

    def accept_diagnostics(self,raw):
        if not 0<len(raw)<=MAX_DIAGNOSTICS:raise ValueError('Diagnostics ZIP exceeds the size limit')
        try:
            with zipfile.ZipFile(io.BytesIO(raw))as z:
                names=z.namelist();total=0
                if not names or len(names)>1024 or len(names)!=len(set(names)):raise ValueError('Invalid diagnostics file list')
                for item in z.infolist():
                    name=item.filename.replace('\\','/')
                    if name.startswith('/')or ':'in name or any(p in('..','')for p in name.rstrip('/').split('/')):
                        raise ValueError('Invalid diagnostics path')
                    if item.flag_bits&1 or (item.external_attr>>16)&0o170000==0o120000:
                        raise ValueError('Encrypted or linked diagnostics are not accepted')
                    if name.lower().endswith(('.vhd','.vhdx','.raw')):raise ValueError('Disk images must stay outside the diagnostics ZIP')
                    total+=item.file_size
                if total>32*1024**2:raise ValueError('Uncompressed diagnostics exceed the size limit')
                if z.testzip()is not None:raise ValueError('Diagnostics ZIP failed its CRC check')
        except(zipfile.BadZipFile,RuntimeError)as e:raise ValueError('Unreadable diagnostics ZIP')from e
        checksum=hashlib.sha256(raw).hexdigest()
        with self.condition:
            if self.diagnostics_sha256 and self.diagnostics_sha256!=checksum:raise ValueError('Conflicting Windows diagnostics')
            tmp=self.folder/'windows_diagnostics.zip.tmp';tmp.write_bytes(raw);tmp.chmod(0o600)
            os.replace(tmp,self.folder/'windows_diagnostics.zip')
            self.diagnostics_sha256=checksum;self.client_seen=True;self.last_poll=time.monotonic()
            atomic(self.folder/'windows_diagnostics_receipt.json',{'sha256':checksum,'bytes':len(raw)})
            self.condition.notify_all()
        return checksum

    def accept(self,stage,identity,data):
        if not isinstance(data,dict):raise ValueError('A receipt must be a JSON object')
        with self.condition:
            if stage=='connect':
                if data.get('session_id')!=self.id or data.get('protocol')!=PROTOCOL or data.get('client_revision')!=CLIENT_REVISION:
                    raise ValueError('Download the Windows ZIP from the current Mac session')
                validate_volume(data['pool'])
                if self.system is not None and digest(self.system)!=digest(data):raise ValueError('A second Windows client attempted to connect')
                self.system=data;atomic(self.folder/'windows_system.json',data)
            elif stage=='error':
                self.error=str(data.get('error','Windows reported an error'))[:4000]
                atomic(self.folder/'windows_error.json',data)
            elif stage=='finished':
                self.finished=data;atomic(self.folder/'windows_finished.json',data)
            else:
                if identity!=self.phase['id']:raise ValueError('Unexpected phase receipt')
                key=(stage,identity)
                if key in self.receipts and digest(self.receipts[key])!=digest(data):raise ValueError('Conflicting receipt')
                self.receipts[key]=data
                atomic(self.folder/(identity+'_'+stage+'.json'),data)
            self.client_seen=True;self.last_poll=time.monotonic();self.condition.notify_all()

    def wait(self,stage,identity='',timeout=300,ignore_error=False):
        until=time.monotonic()+timeout
        with self.condition:
            while True:
                value=self.system if stage=='connect'else(self.finished if stage=='finished'else self.receipts.get((stage,identity)))
                if value is not None:return value
                if self.error and not ignore_error:raise RuntimeError(self.error)
                if time.monotonic()>until:raise RuntimeError('Timed out waiting for Windows '+stage)
                if stage!='connect'and time.monotonic()-self.last_poll>120:raise RuntimeError('Windows stopped responding; diagnostics retained')
                self.condition.wait(1)


def server_for(session,address=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def reply(self,status,value,kind='application/json; charset=utf-8'):
            raw=value if isinstance(value,bytes)else json.dumps(value,ensure_ascii=False).encode()
            self.send_response(status);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
        def dispatch(self):
            try:
                peer=ipaddress.ip_address(self.client_address[0])
                if not(peer.is_loopback or peer in ipaddress.ip_network('192.168.64.0/24')):return self.reply(403,{'error':'private_network_only'})
                path=urlsplit(self.path).path
                if path=='/windows/'+session.token+'.zip'and self.command=='GET':return self.reply(200,session.windows_zip,'application/zip')
                if not hmac.compare_digest(self.headers.get('Authorization',''),'Bearer '+session.token):return self.reply(401,{'error':'invalid_client'})
                if path=='/client/phase'and self.command=='GET':return self.reply(200,session.view())
                if self.command!='POST':return self.reply(404,{'error':'not_found'})
                size=int(self.headers.get('Content-Length','0'))
                if path=='/client/diagnostics':
                    if not 0<size<=MAX_DIAGNOSTICS:return self.reply(413,{'error':'diagnostics_size'})
                    return self.reply(200,{'saved':True,'sha256':session.accept_diagnostics(self.rfile.read(size))})
                if not 0<size<=512*1024:return self.reply(413,{'error':'message_size'})
                data=json.loads(self.rfile.read(size));parts=path.strip('/').split('/')
                if parts[:1]!=['client']or len(parts)not in(2,3):return self.reply(404,{'error':'not_found'})
                stage=parts[1];identity=parts[2]if len(parts)==3 else''
                if stage not in('connect','error','finished','prepared','loaded','result','cleaned'):return self.reply(404,{'error':'not_found'})
                session.accept(stage,identity,data);return self.reply(200,{'saved':True})
            except(ValueError,KeyError,TypeError)as e:return self.reply(409,{'error':str(e)[:300]})
        do_GET=dispatch
        do_POST=dispatch
    server=ThreadingHTTPServer(address or(BIND,PORT),Handler)
    server.daemon_threads=True
    return server


def summarize(report):
    rows=[]
    for r in report['phases']:
        if 'measurement'not in r:continue
        m=r['measurement'];rows.append({'key':r['key'],'kind':r['kind'],'condition':r['condition'],
            **m,'free_bytes':r['load']['volume']['free_bytes'],'disk_files':len(r['operations'])})
    return {'protocol':PROTOCOL,'id':report['id'],'scope':report['plan']['scope'],'phases':rows,
        'complete_and_valid':len(rows)==8 and report.get('cleanup_complete')is True and not report.get('error'),
        'cleanup_complete':report.get('cleanup_complete',False),'error':report.get('error')}


def write_report(folder,report):
    import csv
    import html
    summary=summarize(report)
    if summary['complete_and_valid']:
        try:
            from analyze_disk import analyze_folder
            independent=analyze_folder(folder)
            atomic(folder/'independent_check.json',independent)
        except Exception as e:
            summary['complete_and_valid']=False
            summary['error']='Independent validation failed: '+str(e)
    atomic(folder/'summary.json',summary)
    with(folder/'summary.csv').open('w',encoding='utf-8-sig',newline='')as f:
        columns=['key','condition','disk_files','free_bytes','within_2s','planned','availability_percent','p95_ms']
        writer=csv.DictWriter(f,fieldnames=columns,extrasaction='ignore');writer.writeheader();writer.writerows(summary['phases'])
    table=''.join('<tr>'+''.join('<td>'+html.escape(str(r.get(k,'')))+'</td>'for k in('key','disk_files','free_bytes','within_2s','p95_ms'))+'</tr>'for r in summary['phases'])
    text='<!doctype html><meta charset="utf-8"><style>body{font:18px Georgia;max-width:1100px;margin:40px auto}td,th{padding:10px;border:1px solid #ccc}table{border-collapse:collapse}</style><h1>Дисковый сценарий</h1>'
    text+='<p>Проверка всех данных: '+str(summary['complete_and_valid'])+'</p><p>Реальное заполнение отдельного NTFS-тома файлами дисков. Допуск выполняют СД и СР. СВ приостановлен; дополнительные ВМ UTM не запускаются.</p>'
    text+='<table><tr><th>Замер</th><th>Файлы дисков</th><th>Свободно, байт</th><th>За 2 с из 12</th><th>p95 завершений, мс</th></tr>'+table+'</table>'
    text+='<p>Двенадцать операций внутри замера не являются независимыми экспериментами. Три пары сравниваются отдельно. Ошибки и тайм-ауты входят в знаменатель доступности. Полный том подтверждается реальной ошибкой записи Windows 112 или 39; иные ошибки не принимаются за disk-full.</p>'
    if summary['error']:text+='<p>Ошибка: '+html.escape(str(summary['error']))+'</p>'
    (folder/'report.html').write_text(text)
    dest=Path.home()/'Desktop'/('disk_capacity_'+report['id']+'.zip')
    with zipfile.ZipFile(dest,'w',zipfile.ZIP_DEFLATED)as z:
        for p in sorted(folder.rglob('*')):
            if p.is_file():z.write(p,str(p.relative_to(folder)))
    print('\nАрхив результатов на рабочем столе Mac:\n'+str(dest),flush=True)


def start(cleanup=False):
    if platform.system()!='Darwin':raise RuntimeError('Запусти этот файл на Mac, на котором работает стенд UTM.')
    STATE.mkdir(parents=True,exist_ok=True);STATE.chmod(0o700)
    lock=(STATE/'experiment.lock').open('a');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    active=STATE/'active.json'
    if cleanup:
        if not active.exists():print('Нет незавершённого дискового опыта.');return
        saved=json.loads(active.read_text());remote('restore',saved['id']);active.unlink()
        print('СР восстановлен. Если Windows была закрыта, отдельно выполни в ней windows/Cleanup-Disk.cmd.');return
    if active.exists():raise RuntimeError('Сначала выполни Cleanup-Disk.command и Windows Cleanup-Disk.cmd.')
    if shutil.disk_usage(STATE).free<8*1024**3:raise RuntimeError('Освободи не менее 8 ГиБ на Mac перед созданием тестового тома.')
    identity=time.strftime('%Y%m%d_%H%M%S',time.gmtime())+'_'+uuid4().hex[:8]
    folder=STATE/'reports'/identity;folder.mkdir(parents=True)
    p=plan(secrets.choice(['without_pattern','protected']))
    report={'protocol':PROTOCOL,'id':identity,'plan':p,'plan_sha256':digest(p),'source_manifest':source_manifest(),
        'started_at_utc':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),'phases':[],'cleanup_complete':False,
        'mac_environment':{'os':platform.platform(),'python':sys.version}}
    atomic(folder/'experiment.json',report);atomic(folder/'plan.json',p)
    session=Session(identity,folder);server=server_for(session)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    setup_attempted=False
    try:
        ssh('mkdir -p "$HOME/'+REMOTE+'"')
        scp(*(HERE/name for name in('remote_disk.py','manager_disk.py','protocol.py')),MANAGER+':'+REMOTE+'/')
        setup_attempted=True
        atomic(active,{'id':identity,'folder':str(folder)})
        print('Подготовка СР: проверка обоих режимов на всех репликах до запуска Windows.',flush=True)
        remote('capture',identity);fetch('original.json',folder)
        report['server_preflight']=fetch('preflight.json',folder)
        report['server_setup']=fetch('service_setup.json',folder)
        if report['server_preflight'].get('verified')is not True or report['server_setup'].get('verified')is not True:
            raise RuntimeError('Предварительная проверка СР не подтверждена')
        atomic(folder/'experiment.json',report)
        print('\nВ Windows открой эту ссылку в браузере:\n'+API+'/windows/'+session.token+'.zip',flush=True)
        print('Распакуй ZIP и запусти windows/Start-Disk.cmd. Подтверди UAC. Оба терминала оставь открытыми.',flush=True)
        system=session.wait('connect',timeout=600)
        initial_volume=system['pool']
        version=None
        for index,step in enumerate(p['phases'],1):
            if index>1:time.sleep(p['cooldown_seconds'])
            if source_manifest()!=report['source_manifest']:raise RuntimeError('Исходные файлы изменились во время серии.')
            step={**step,'id':step['key']+'_'+identity,'index':index}
            record={**step};report['phases'].append(record)
            atomic(folder/'experiment.json',report)
            print(f"\n[{index}/8] {step['key']}",flush=True)
            session.set_phase('prepare',**step)
            prepared=session.wait('prepared',step['id'])
            if prepared['phase_id']!=step['id']or prepared['warmups']!=2 or prepared['payload_bytes']!=p['payload_bytes']:
                raise RuntimeError('Измеритель не подтвердил подготовку VS Code до заполнения тома.')
            if not prepared.get('editor_version'):raise RuntimeError('Версия редактора не зафиксирована')
            version=version or prepared['editor_version']
            if prepared['editor_version']!=version:raise RuntimeError('Версия редактора изменилась')
            remote(step['condition'],step['id'])
            admission=fetch(step['id']+'.json',folder)
            operations=validate_admission(admission,step['condition'])if step['kind']=='comparison'else[]
            if step['kind']!='comparison'and(admission['requests']or any(any(b[k].values())for b in admission['snapshot']['budgets']for k in('allocated','reserved'))):raise RuntimeError('Контрольный учёт не пуст')
            record['admission']=admission;record['operations']=operations
            session.set_phase('fill',**step,operations=operations)
            load=session.wait('loaded',step['id']);validate_load(load,step,operations,initial_volume)
            record['load']=load
            session.set_phase('go',**step)
            result=session.wait('result',step['id'],timeout=150)
            if digest(result['load'])!=digest(load)or digest(result['prepared'])!=digest(prepared):raise RuntimeError('Первичные квитанции отличаются от итогового измерения')
            validate_load({**load,'volume':result['volume_at_end']},step,operations,initial_volume)
            measured=summarize_measurement(result,step);record['measurement']=measured
            cleaned=session.wait('cleaned',step['id'])
            validate_volume(cleaned['volume'])
            if cleaned.get('verified')is not True or cleaned['volume']['serial']!=initial_volume['serial']or abs(cleaned['volume']['free_bytes']-initial_volume['free_bytes'])>8*1024**2:raise RuntimeError('Освобождение тестового тома не подтверждено')
            record['cleaned']=cleaned;record['valid']=True
            atomic(folder/'experiment.json',report)
            print('Данные проверены: '+str(measured['within_2s'])+'/12 за две секунды.',flush=True)
            if step['kind']in('control','recovery')and measured['within_2s']!=12:
                raise RuntimeError('Контроль без нагрузки или восстановление не дали 12/12. Причину нужно проверить до вывода о доступности.')
        session.set_phase('finish')
    except(Exception,KeyboardInterrupt)as e:
        report['error']='Остановлено пользователем'if isinstance(e,KeyboardInterrupt)else str(e)
        session.set_phase('failed',error=report['error'])
        print('\nСерия остановлена: '+report['error'],flush=True)
    finally:
        remote_restored=False
        if setup_attempted:
            try:
                remote('restore',identity);service_restored=fetch('service_restored.json',folder)
                if service_restored.get('verified')is not True or service_restored.get('service_spec_restored')is not True:
                    raise RuntimeError('Восстановление исходной конфигурации СР не подтверждено')
                if service_restored.get('ledger_not_captured')is not True:fetch('restored.json',folder)
                report['server_restored']=service_restored;remote_restored=True
            except Exception as e:report['restore_error']=str(e)
        if session.client_seen:
            try:finished=session.wait('finished',timeout=90,ignore_error=True)
            except Exception as e:finished={'error':str(e)}
            report['windows_cleanup']=finished
            report['windows_diagnostics_received']=session.diagnostics_sha256 is not None
            report['cleanup_complete']=remote_restored and finished.get('cleanup',{}).get('verified')is True and finished.get('cleanup',{}).get('vhd_removed')is True
        if remote_restored and active.exists():active.unlink()
        server.shutdown();server.server_close()
        report['finished_at_utc']=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())
        atomic(folder/'experiment.json',report);write_report(folder,report)


if __name__=='__main__':
    args=argparse.ArgumentParser();args.add_argument('--cleanup',action='store_true')
    start(args.parse_args().cleanup)
