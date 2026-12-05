import fcntl
import json
import secrets
import shutil
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4
import zipfile

from utm_base import Adapter,UTM,STATE,RESOURCE,atomic,now
from run_pair import (Session,server_for,preflight,PARAMS,API,request,check,
    wait_running,connect_guest,bootstrap,sleep_until,clean_owned,verify_inventory,
    GuestConnectionError,hold_guest_for_diagnostics,redact_secrets)


def main():
    STATE.mkdir(parents=True,exist_ok=True);STATE.chmod(0o700)
    lock=(STATE/'experiment.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    active=STATE/'active.json'
    check(not active.exists(),'Остался незавершённый опыт. Сначала Cleanup-Pair.command из новой папки.')
    utm=UTM();initial=preflight(utm)
    session_id=time.strftime('%Y%m%d_%H%M%S',time.gmtime())+'_'+uuid4().hex[:8]
    folder=STATE/'reports'/session_id;folder.mkdir(parents=True)
    adapter=Adapter(STATE/'adapters'/session_id,utm);adapter.ready()
    session=Session(adapter,folder,session_id,secrets.token_hex(24))
    server=server_for(session)
    report={'protocol':'cw-guest-check-v3','id':session_id,'phases':[],
        'started_at_utc':now(),'initial_inventory':initial,'requests_planned':1,
        'passed':False,'scope':'One disposable Alpine guest: bootstrap, network, CPU/RAM load; no VS Code availability measurement'}
    atomic(folder/'experiment.json',report)
    atomic(active,{'id':session_id,'folder':str(folder)})
    threading.Thread(target=server.serve_forever,daemon=True).start()
    try:
        print('Проверка одной временной ВМ. Windows-измеритель запускать не нужно.',flush=True)
        print('Квоты и микросервисы кластера в этой проверке не меняются.',flush=True)
        session.allow_creation(True)
        op=str(uuid4());message={'operation_id':op,'params':PARAMS,'resource':RESOURCE}
        code,answer=request(API,'/vms',message,session.sv_key)
        report['request']={'message':message,'http_status':code,'response':answer}
        check(code==202,'Адаптер не принял проверочную заявку.')
        row=wait_running(adapter,[op])[0]
        verify_inventory(adapter,initial,[row['vm_id']])
        report['vm_id']=row['vm_id'];report['vm_name']=row['name']
        connect_guest(session,row)
        bootstrap(session,[row])
        print('Связь установлена; проверка нагрузки 40 секунд…',flush=True)
        start=time.monotonic();sleep_until(40);end=time.monotonic()
        session.wait_end_samples([op],end)
        evidence=session.evidence([op],start,end)
        report['load_evidence']=evidence
        report['passed']=all(v['load_coverage_valid'] for v in evidence)
        check(report['passed'],'Связь есть, но нагрузка не прошла проверку. Сохранены гостевые счётчики.')
        print('ПРОВЕРКА ПРОЙДЕНА: агент доступен, вычисления и память подтверждены.',flush=True)
    except (Exception,KeyboardInterrupt) as error:
        report['error']='Остановлено пользователем' if isinstance(error,KeyboardInterrupt) else str(error)
        print('ПРОВЕРКА ОСТАНОВЛЕНА: '+report['error'],flush=True)
        if isinstance(error,GuestConnectionError):
            try:hold_guest_for_diagnostics(error)
            except (KeyboardInterrupt,EOFError):pass
    finally:
        try:
            report['cleanup']=clean_owned(adapter,session)
            verify_inventory(adapter,initial,[])
            report['cleanup_complete']=True;active.unlink()
        except (Exception,KeyboardInterrupt) as error:
            report['cleanup_error']=str(error) or 'Очистка прервана'
            print('Очистка не закончена. Запусти Cleanup-Pair.command из новой папки.',flush=True)
        try:atomic(folder/'utm_final.json',adapter.snapshot())
        except Exception as error:report['snapshot_error']=str(error)
        events=adapter.state/'events.jsonl'
        if events.exists():shutil.copy2(events,folder/'utm_events.jsonl')
        report['finished_at_utc']=now();atomic(folder/'experiment.json',report)
        redact_secrets(folder,[adapter.owner,session.token,session.sv_key]+[g['token'] for g in session.guests.values()])
        destination=Path.home()/'Desktop'/('cw_guest_check_'+session_id+'.zip')
        try:
            with zipfile.ZipFile(destination,'w',zipfile.ZIP_DEFLATED) as out:
                for path in sorted(folder.iterdir()):
                    if path.is_file():out.write(path,path.name)
            print('\nАрхив проверки на рабочем столе Mac:\n'+str(destination),flush=True)
        finally:
            server.shutdown();server.server_close();lock.close()
    return 0 if report['passed'] and report.get('cleanup_complete') else 1


if __name__=='__main__':
    try:raise SystemExit(main())
    except KeyboardInterrupt:raise SystemExit('Остановлено. Если есть временная ВМ, запусти Cleanup-Pair.command.')
    except Exception as error:raise SystemExit('ОШИБКА: '+str(error))
