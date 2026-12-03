"""Actual SD/SR HTTP requests and independent UTM evidence. Run in the overlay."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import threading
import time
from urllib.request import Request,build_opener,ProxyHandler
from urllib.error import HTTPError
from uuid import uuid4

API='http://192.168.64.1:8099'
LIMIT={'vm_count':1,'disk_bytes':16*1024**3,'ram_mib':2048,'cpu_mcpu':4000}
RESOURCE={'vm_count':1,'disk_bytes':4*1024**3,'ram_mib':512,'cpu_mcpu':1000}
ROOT=Path('/demo/results')

def key(name):return (Path('/run/secrets')/name).read_text().strip()
def request(base,path,body=None,token=None,method=None):
    headers={'Content-Type':'application/json'}
    if token:headers['Authorization']='Bearer '+token
    raw=None if body is None else json.dumps(body).encode()
    req=Request(base+path,data=raw,headers=headers,method=method or ('GET' if body is None else 'POST'))
    try:r=build_opener(ProxyHandler({})).open(req,timeout=10)
    except HTTPError as e:r=e
    with r:return r.code,json.loads(r.read())
def checked(base,path,body=None,token=None,method=None):
    status,data=request(base,path,body,token,method)
    if status!=200:raise RuntimeError('HTTP '+str(status)+' for '+path+': '+json.dumps(data,ensure_ascii=False))
    return data
def check(condition,message):
    if not condition:raise RuntimeError(message)
def pausepoint(message,interactive):
    print('\n'+message,flush=True)
    if interactive:input('Сделайте снимок экрана и нажмите Enter: ')
def payload(disk=4):
    return {'request_id':str(uuid4()),'project_id':'coursework','template_id':'base-vm',
            'vcpu_count':1,'cpu_limit_mcpu':1000,'ram_mib':512,'disk_max_gib':disk}
def server(snapshot):return next(r for r in snapshot['budgets'] if r['scope']=='server')
def rpc(path,body=None):return checked('http://pattern_sr:8000',path,body,key('admin_key'))
def backend():return checked(API,'/demo/snapshot',token=key('sv_key'))
def ready():
    expected=int(os.environ.get('EXPECTED_SV_REPLICAS','1'))
    addresses={r[4][0] for r in socket.getaddrinfo('tasks.pattern_sv',8000,family=socket.AF_INET,type=socket.SOCK_STREAM)}
    check(len(addresses)==expected,'Waiting for all SV tasks')
    for address in addresses:
        data=checked('http://'+address+':8000','/health/ready')
        check(data.get('backend')=='utm' and data.get('real_vms') is True,'SV task is not using real UTM')
    checked('http://pattern_sd:8000','/health/ready')

def wait_ready():
    deadline=time.monotonic()+60
    while True:
        try:return ready()
        except Exception:
            if time.monotonic()>=deadline:raise
            time.sleep(2)

def capture():
    ROOT.mkdir(parents=True,exist_ok=True)
    original=ROOT/'original_ledger_limits.json'
    if not original.exists():
        old=rpc('/lab/snapshot')
        check(old['config']['mode']=='protected','Expected protected mode')
        original.write_text(json.dumps(old,ensure_ascii=False,indent=2))
        os.chmod(original,0o600)
    rpc('/lab/worker/pause',{})

def run(interactive=True):
    ROOT.mkdir(parents=True,exist_ok=True)
    folder=ROOT/('demo_'+time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())+'_'+uuid4().hex[:6]);folder.mkdir()
    report={'started_at':time.time(),'passed':False,'backend':'utm','guest_boot_verified':False}
    mutated=False
    def save():
        text=json.dumps(report,ensure_ascii=False,indent=2)+'\n'
        (folder/'report.json').write_text(text)
        (ROOT/'last_report.json').write_text(text)
    try:
        wait_ready();initial=backend();report['utm_before']=initial
        check(initial['active_records']==0,'Previous real VM is not cleaned up; use Cleanup-Demo.command')
        check(not any(v['name'].startswith('cw-demo-') for v in initial['inventory']),'Unexpected demo VM exists; do not reset accounting')
        old=rpc('/lab/snapshot');report['ledger_before_reset']=old
        check(old['config']['mode']=='protected','Expected protected mode')
        original=ROOT/'original_ledger_limits.json'
        if not original.exists():original.write_text(json.dumps(old,ensure_ascii=False,indent=2))
        rpc('/lab/reset',{'limit':LIMIT,'mode':'protected','paused':True,'rate_limit':1000});mutated=True
        print('ОПЫТЫ С НАСТОЯЩЕЙ ВМ UTM. Проверки квот выполняют СД и СР.',flush=True)
        print('Квота: 1 новая ВМ, общий диск 16 ГиБ. Рабочая конфигурация: 512 МиБ RAM, 1 vCPU, диск 4 ГиБ.',flush=True)
        for vm in initial['inventory']:print(vm['id'],vm['status'],vm['name'],flush=True)
        pausepoint('[1/4] Исходное состояние. Демонстрационных копий нет.',interactive)
        status,body=request('http://pattern_sd:8000','/api/v1/vm-requests',payload(20),key('attacker_key'))
        report['disk_refusal']={'http_status':status,'response':body}
        print('Заявка на диск 20 ГиБ при квоте 16 ГиБ → HTTP',status,json.dumps(body,ensure_ascii=False),flush=True)
        check(status==409,'Oversized disk was not rejected by the pattern')
        check(body.get('reason')=='quota_exceeded','Expected the disk quota refusal reason')
        snap=rpc('/lab/snapshot');report['after_disk_refusal']=snap
        check(server(snap)['reserved']['vm_count']==0 and server(snap)['allocated']['vm_count']==0,'Refusal changed the budget')
        refusal_backend=backend();report['after_disk_utm']=refusal_backend
        check(refusal_backend['active_records']==0,'Refused request reached the real UTM adapter')
        before_ids={v['id'] for v in initial['inventory']}
        check({v['id'] for v in refusal_backend['inventory']}==before_ids,'UTM inventory changed during the rejected request')
        print('Список ВМ не изменился. В СР: выделено 0, зарезервировано 0 ВМ.',flush=True)
        pausepoint('[2/4] Отказ по дисковой квоте. Новых объектов UTM нет.',interactive)
        barrier=threading.Barrier(3)
        def send(actor):
            data=payload();barrier.wait(timeout=10)
            code,result=request('http://pattern_sd:8000','/api/v1/vm-requests',data,key(actor))
            return {'actor':actor.removesuffix('_key'),'request_id':data['request_id'],'http_status':code,'response':result}
        with ThreadPoolExecutor(max_workers=3) as pool:responses=list(pool.map(send,['user_key','attacker_key','attacker_key']))
        report['parallel']=responses
        for r in responses:print(r['actor'],'→ HTTP',r['http_status'],json.dumps(r['response'],ensure_ascii=False),flush=True)
        check(sorted(r['http_status'] for r in responses)==[202,409,409],'Expected one SD admission and two SD refusals')
        check(all(r['response'].get('reason')=='quota_exceeded' for r in responses if r['http_status']==409),'A parallel refusal was unrelated to quota')
        admitted=next(r for r in responses if r['http_status']==202)
        op=admitted['response']['operation_id'];report['accepted_operation_id']=op
        before=rpc('/lab/snapshot');report['before_execution']=before
        check(server(before)['reserved']==RESOURCE and server(before)['allocated']['vm_count']==0,'Reservation is not exactly one VM')
        check(backend()['active_records']==0,'Execution started while the SR worker was paused')
        print('Итого: принято 1, отклонено 2. СР зарезервировал одну ВМ.',flush=True)
        pausepoint('[3/4] Одновременный допуск: квота соблюдена ещё до создания ВМ.',interactive)
        rpc('/lab/worker/resume',{})
        print('СВ получил работу. Ожидается создание и запуск копии в UTM…',flush=True)
        deadline=time.monotonic()+180;last=None
        while time.monotonic()<deadline:
            status,body=request('http://pattern_sd:8000','/api/v1/vm-requests/'+op,token=key(admitted['actor']+'_key'))
            check(status==200,'Cannot read the accepted operation status')
            state=body.get('state')
            if state!=last:print('Состояние заявки:',state,flush=True);last=state
            if state=='completed':break
            if state=='failed':raise RuntimeError('Execution failed')
            time.sleep(1)
        else:raise RuntimeError('UTM did not complete within 180 seconds; reservation is retained')
        after=backend();ledger=rpc('/lab/snapshot');report['utm_after']=after;report['after_execution']=ledger
        active=[r for r in after['records'] if r['state']!='deleted']
        check(len(active)==1 and active[0]['operation_id']==op and active[0]['state']=='running','UTM result does not match the admitted operation')
        vm_id=active[0]['vm_id'];before_ids={v['id'] for v in initial['inventory']};after_ids={v['id'] for v in after['inventory']}
        check(after_ids-before_ids=={vm_id},'The UTM inventory did not gain exactly the admitted VM')
        baseline={v['id']:(v['name'],v['status']) for v in initial['inventory']}
        check(all((v['name'],v['status'])==baseline[v['id']] for v in after['inventory'] if v['id'] in baseline),'An existing VM changed state during the demonstration')
        check(server(ledger)['allocated']==RESOURCE and all(n==0 for n in server(ledger)['reserved'].values()),'Resources were not transferred from reservation to allocation')
        print('UTM: новая ВМ',vm_id,active[0]['name'],'started',flush=True)
        print('Учёт СР: выделено 1 ВМ; временный резерв 0. Отказанные заявки не вызвали создание.',flush=True)
        print('Допуск, резервирование и запуск процесса ВМ подтверждены. Загрузку Linux покажите в консоли новой ВМ.',flush=True)
        report['passed']=True;report['real_vm_id']=vm_id;save()
        pausepoint('[4/4] Откройте новую cw-demo-… в UTM, войдите через Alt+F2 как root и выполните uname -m и free -m.',interactive)
    except Exception as error:
        report['error']=str(error);save()
        if mutated:
            try:rpc('/lab/worker/pause',{})
            except Exception:pass
        print('ПРОВЕРКА ОСТАНОВЛЕНА:',str(error),flush=True)
        print('Учёт и журналы сохранены. Для контролируемой очистки используйте Cleanup-Demo.command.',flush=True)
        return 1
    finally:
        report['finished_at']=time.time();save();print('Отчёт:',str(folder/'report.json'),flush=True)
    return 0

def restore_limits():
    snap=backend();check(snap['active_records']==0,'A real VM is still registered in the adapter')
    check(not any(v['name'].startswith('cw-demo-') for v in snap['inventory']),'A demo VM is still present in UTM')
    path=ROOT/'original_ledger_limits.json'
    if path.exists():
        old=json.loads(path.read_text());budgets={b['scope']:b['limits'] for b in old['budgets']}
        rpc('/lab/reset',{'limit':budgets['server'],'project_limit':budgets['project:coursework'],
                         'mode':'protected','paused':bool(old['config']['paused']),'rate_limit':int(old['config']['rate_limit'])})
    else:rpc('/lab/worker/resume',{})
    if path.exists():path.rename(ROOT/('restored_ledger_'+str(time.time_ns())+'.json'))
    print('Исходные квоты восстановлены. Протоколы опыта сохранены.',flush=True)

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['run','capture','pause','restore']);parser.add_argument('--no-pause',action='store_true');args=parser.parse_args()
    if args.action=='run':raise SystemExit(run(not args.no_pause))
    if args.action=='pause':rpc('/lab/worker/pause',{})
    elif args.action=='capture':capture()
    else:restore_limits()
