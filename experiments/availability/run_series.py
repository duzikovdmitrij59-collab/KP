import argparse
import copy
import fcntl
import hashlib
import io
import json
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import threading
import time
from uuid import UUID, uuid4
import zipfile

import run_pair as pair
from analyze_pair import read_measurement
from analyze_series import analyze_phase, write_report
from series_plan import PROTOCOL, make_plan, phase_id, plan_hash


class SeriesSession(pair.Session):
    def make_windows_zip(self):
        raw=super().make_windows_zip();out=io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as dest:
            for name in source.namelist():
                content=source.read(name)
                if name=='windows/connection.json':
                    value=json.loads(content)
                    value.update(session_timeout_minutes=150, require_editor_cleanup=True, series_protocol=PROTOCOL)
                    content=json.dumps(value).encode()
                dest.writestr(name,content)
        return out.getvalue()

    def issue_phase(self,condition):
        pair.check(condition==self.step['condition'],'Unexpected phase condition')
        identity=phase_id(self.id,self.step)
        with self.lock:
            pair.check(identity not in self.issued_phases,'Phase was already issued')
            self.issued_phases[identity]=condition
            self.phase={'state':'prepare','id':identity,'condition':condition,
                        'label':self.step['label'],'index':self.step_index,'total':8}
        self.client_event('EDITOR_PREPARATION_REQUESTED',run_id=identity,key=self.step['key'])
        return identity

    def phase_view(self):
        value=super().phase_view()
        with self.lock:value.update({k:self.phase[k] for k in ('label','index','total') if k in self.phase})
        return value


def archive_report(folder):
    path=Path.home()/'Desktop'/('vscode_availability_series_'+folder.name+'.zip')
    with zipfile.ZipFile(path,'w',zipfile.ZIP_DEFLATED) as out:
        for item in sorted(folder.rglob('*')):
            if item.is_file():out.write(item,str(item.relative_to(folder)))
    print('\nИтоговый архив на рабочем столе:\n'+str(path),flush=True)
    return path


def source_manifest():
    extensions={'.py','.ps1','.js','.sh','.command','.cmd','.applescript'}
    result={}
    for path in sorted(pair.HERE.rglob('*')):
        if path.is_file() and path.suffix in extensions and '__pycache__' not in path.parts:
            result[str(path.relative_to(pair.HERE))]=hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def measure_step(session,adapter,initial,report,step,index):
    folder=session.folder;session.step=step;session.step_index=index
    identity=phase_id(session.id,step)
    record={**copy.deepcopy(step),'id':identity,'status':'preparing',
            'started_at_utc':pair.now(),'inventory_file':identity+'_vms.json',
            'requests_file':identity+'_requests.json','ledger_file':identity+'_ledger.json',
            'after_file':identity+'_after.json'}
    report['phases'].append(record)
    pair.atomic(folder/'experiment.json',report)
    pair.check(not adapter.inflight,'A prior VM creation is still running')
    pair.verify_inventory(adapter,initial,[])
    pair.remote('reset')
    print(f"\n[{index}/8] {step['label']}",flush=True)
    session.prepare_phase(step['condition'])
    pair.check(source_manifest()==report['source_manifest'],'Исходные файлы изменились во время серии.')
    expected=report.get('editor_version')
    if expected:
        pair.check(session.phase['prepared']['editor_version']==expected,'Версия VS Code изменилась между замерами.')
    session.allow_creation(True)
    rows=[];ops=[];requests=[]
    pair.atomic(folder/record['requests_file'],requests)
    if step['condition']=='protected':
        pair.remote('protected')
        admission=pair.download_remote('protected_admission.json',folder/record['requests_file'])
        accepted=[r for r in admission['requests'] if r['http_status']==202]
        pair.check(len(accepted)==1,'В защищённом режиме должна быть допущена одна заявка.')
        op=str(UUID(accepted[0]['response']['operation_id']))
        rows=pair.wait_running(adapter,[op])
        pair.check(sum(r['state']!='deleted' for r in adapter.records.values())==1,'В СВ передано больше одной операции.')
    else:
        for number in range(step['vm_count']):
            op=str(uuid4());message={'operation_id':op,'params':pair.PARAMS,'resource':pair.RESOURCE}
            code,answer=pair.request(pair.API,'/vms',message,session.sv_key)
            requests.append({'message':message,'http_status':code,'response':answer})
            pair.atomic(folder/record['requests_file'],requests)
            pair.check(code==202,'Не принята прямая заявка на создание ВМ.')
            ops.append(op);created=pair.wait_running(adapter,[op])[0]
            print(f"Создана ВМ {number+1}/{step['vm_count']}",flush=True)
            pair.connect_guest(session,created)
        if ops:rows=pair.wait_running(adapter,ops)
    pair.verify_inventory(adapter,initial,[r['vm_id'] for r in rows])
    pair.atomic(folder/record['inventory_file'],adapter.snapshot())
    if rows:ops=pair.bootstrap(session,rows)
    session.allow_creation(False)

    def release():
        pair.remote('pause')
        ledger=pair.download_remote('before_cleanup.json',folder/record['ledger_file'])
        if step['condition']=='protected':
            pair.verify_ledger(ledger,rows[0]['operation_id'],rows[0]['vm_id'])
        pair.clean_owned(adapter,session)
        pair.verify_inventory(adapter,initial,[])
        pair.atomic(folder/record['after_file'],adapter.snapshot())

    record.update(status='measuring')
    pair.atomic(folder/'experiment.json',report)
    record.update(session.measure(step['condition'],ops,release_load=release))
    record.update(status='collected',finished_at_utc=pair.now())
    pair.atomic(folder/'experiment.json',report)
    check=analyze_phase(folder,record,step,initial,report['plan'])
    record['validation']={k:v for k,v in check.items() if k not in ('outcomes','guest_load_evidence','host_cpu')}
    pair.atomic(folder/'experiment.json',report)
    pair.check(check['measurement_valid'],'Измеритель не подтвердил все 12 исходов. Диагностика сохранена.')
    pair.check(check.get('editor_cleanup_verified'),'Не подтверждено закрытие отдельного окна измерителя. Серия остановлена.')
    report.setdefault('editor_version',check['editor_version'])
    configuration={k:check[k] for k in ('editor_version','cpu_count','ram_bytes')}
    report.setdefault('working_configuration',configuration)
    pair.check(configuration==report['working_configuration'],'Конфигурация рабочей Windows-ВМ изменилась между замерами.')
    if step['kind']=='control':
        pair.check(check['valid'] and check['within_2s']==12,
                   'Контроль без дополнительных ВМ не прошёл: проверьте отчёт до нагрузочных запусков.')
    print('Замер сохранён: '+str(check.get('within_2s'))+'/12. Данные '+('валидны.' if check['valid'] else 'требуют проверки: '+'; '.join(check['errors'])),flush=True)
    return check


def start(cleanup=False):
    pair.STATE.mkdir(parents=True,exist_ok=True);pair.STATE.chmod(0o700)
    lock=(pair.STATE/'experiment.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    active=pair.STATE/'active.json';utm=pair.UTM()
    initial=pair.preflight(utm,cleanup)
    if cleanup:
        pair.check(active.exists(),'Нет незавершённого опыта для очистки.')
        saved=json.loads(active.read_text());identity=saved['id'];folder=Path(saved['folder'])
        pair.check(folder==pair.STATE/'reports'/identity and re.fullmatch(r'[0-9]{8}_[0-9]{6}_[a-f0-9]{8}',identity),'Invalid saved series')
        report=json.loads((folder/'experiment.json').read_text())
        if report.get('protocol')!=PROTOCOL:
            lock.close()
            return pair.start(cleanup=True)
    else:
        pair.check(not active.exists(),'Остался незавершённый опыт. Сначала запустите Cleanup-Series.command.')
        identity=time.strftime('%Y%m%d_%H%M%S',time.gmtime())+'_'+uuid4().hex[:8]
        folder=pair.STATE/'reports'/identity;folder.mkdir(parents=True)
        first=secrets.choice(['without_pattern','protected']);plan=make_plan(first)
        report={'protocol':PROTOCOL,'id':identity,'started_at_utc':pair.now(),'plan':plan,
                'plan_sha256':plan_hash(plan),'phases':[],'initial_inventory':initial,
                'source_manifest':source_manifest(),'cleanup_complete':False}
        pair.atomic(folder/'plan.json',plan)
        (folder/'plan.sha256').write_text(report['plan_sha256']+'\n')
        pair.atomic(folder/'experiment.json',report)
    adapter=pair.Adapter(state=pair.STATE/'adapters'/identity,utm=utm)
    if not cleanup:
        adapter.ready();pair.atomic(folder/'preflight.json',adapter.cached_health())
        pair.ssh('mkdir -p "$HOME/'+pair.REMOTE+'"')
        pair.ssh('test ! -e "$HOME/'+pair.REMOTE+'/results/original_sv.json" && test ! -e "$HOME/'+pair.REMOTE+'/results/original_ledger.json"')
        pair.scp(*(pair.HERE/name for name in ('remote_driver.py','remote_manager.py','sv_utm.py')),pair.MANAGER+':'+pair.REMOTE+'/')
        pair.scp(pair.MANAGER+':vm_pattern_swarm34/secrets/sv_key',pair.STATE/'sv_key')
        (pair.STATE/'sv_key').chmod(0o600)
    key=(pair.STATE/'sv_key').read_text().strip();pair.check(len(key)>=24,'Служебный ключ не найден.')
    session=SeriesSession(adapter,folder,identity,key)
    server=pair.server_for(session);stop=threading.Event();sampler=None
    threading.Thread(target=server.serve_forever,daemon=True).start()

    def refresh():
        while not stop.wait(2):adapter.refresh()
    threading.Thread(target=refresh,daemon=True).start()
    try:
        if cleanup:
            report['cleanup_recovered_at_utc']=pair.now()
        else:
            pair.atomic(active,{'id':identity,'folder':str(folder)})
            sampler=pair.HostSampler(folder/'host_metrics.jsonl');sampler.thread.start()
            for label,name in [('mac_model','hw.model'),('host_ram_bytes','hw.memsize'),('host_cpus','hw.logicalcpu')]:
                report[label]=subprocess.check_output(['/usr/sbin/sysctl','-n',name],text=True).strip()
            pair.atomic(folder/'experiment.json',report)
            print('\nПлан сохранён до измерений: контроль, три сравнения и точка с тремя ВМ.',flush=True)
            print('В Windows откройте ссылку и запустите windows/Start-Comparison.cmd:\n'+pair.API+'/windows/'+session.token+'.zip',flush=True)
            print('Оба терминала оставьте открытыми. Смена режимов выполняется автоматически.',flush=True)
            until=time.monotonic()+600
            while not session.connected.wait(1):
                pair.check(time.monotonic()<until,'Измеритель Windows не подключился за 10 минут.')
            report['remote_setup_attempted']=True;pair.atomic(folder/'experiment.json',report)
            pair.remote('setup');report['remote_setup_finished']=True
            for index,step in enumerate(report['plan']['phases'],1):
                if index>1:
                    with session.lock:session.phase={'state':'waiting'}
                    print('Пауза 20 секунд после очистки предыдущего замера.',flush=True)
                    pair.sleep_until(report['plan']['cooldown_seconds'])
                measure_step(session,adapter,initial,report,step,index)
    except (Exception,KeyboardInterrupt) as error:
        report['error']='Остановлено пользователем' if isinstance(error,KeyboardInterrupt) else str(error)
        if report['phases'] and report['phases'][-1].get('status')!='collected':
            report['phases'][-1].update(status='stopped',error=report['error'])
        with session.lock:session.phase={'state':'failed','error':report['error']}
        print('\nСЕРИЯ ОСТАНОВЛЕНА: '+report['error'],flush=True)
        if isinstance(error,pair.GuestConnectionError):pair.hold_guest_for_diagnostics(error)
    finally:
        if active.exists():
            try:
                session.control_all('STOP');session.allow_creation(False)
                if report.get('remote_setup_attempted'):pair.remote('pause')
                pair.clean_owned(adapter,session)
                if not cleanup:pair.verify_inventory(adapter,initial,[])
                if report.get('remote_setup_attempted'):pair.remote('restore')
                report['cleanup_complete']=True;report.pop('cleanup_error',None);active.unlink()
            except (Exception,KeyboardInterrupt) as problem:
                report['cleanup_error']=str(problem);report['cleanup_complete']=False
                print('Очистка не завершена. Запустите Cleanup-Series.command из этой папки.',flush=True)
        stop.set()
        if sampler:sampler.stop.set();sampler.thread.join(timeout=10)
        if report.get('error') and report['phases']:
            last=report['phases'][-1];pending=folder/(last['id']+'.zip')
            until=time.monotonic()+20
            while not pending.exists() and time.monotonic()<until:time.sleep(.25)
            if pending.exists():last.setdefault('archive',pending.name)
        try:
            pair.atomic(folder/'utm_final.json',adapter.snapshot())
            if report.get('remote_setup_attempted'):pair.collect_public_remote(folder)
        except Exception as problem:report['collection_error']=str(problem)
        if (adapter.state/'events.jsonl').exists():shutil.copy2(adapter.state/'events.jsonl',folder/'utm_events.jsonl')
        report['finished_at_utc']=pair.now();pair.atomic(folder/'experiment.json',report)
        try:
            result=write_report(folder,report)
            report['measurements_valid']=result['complete_and_valid']
        except Exception as problem:
            report['analysis_error']=str(problem);report['measurements_valid']=False
            print('Автоматический разбор не завершён: '+str(problem),flush=True)
        pair.atomic(folder/'experiment.json',report)
        with session.lock:
            session.phase={'state':'finished'} if report.get('cleanup_complete') and not report.get('error') else {'state':'failed','error':report.get('error',report.get('cleanup_error','Серия требует проверки'))}
        try:
            pair.redact_secrets(folder,[key,adapter.owner,session.token]+[g['token'] for g in session.guests.values()])
            archive_report(folder)
            pair.sleep_until(5)
        finally:
            server.shutdown();server.server_close();lock.close()
    if cleanup and report.get('cleanup_complete'):
        print('Очистка завершена. Первоначальные результаты и причина остановки сохранены.',flush=True)
        return 0
    if report.get('error') or not report.get('cleanup_complete') or (not cleanup and not report.get('measurements_valid')):
        print('Все полученные данные сохранены. Перед выводами проверьте report.html.',flush=True)
        return 1
    print('Серия завершена. Исходные квоты, исполнитель и ВМ восстановлены.',flush=True)
    return 0


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='Три сравнения VS Code, контроль и промежуточная нагрузка')
    parser.add_argument('--cleanup',action='store_true')
    args=parser.parse_args()
    try:raise SystemExit(start(args.cleanup))
    except KeyboardInterrupt:raise SystemExit('Остановлено. Для восстановления запустите Cleanup-Series.command.')
    except Exception as error:raise SystemExit('ОШИБКА: '+str(error))
