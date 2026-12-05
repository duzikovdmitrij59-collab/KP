"""Private laboratory control; executed inside the existing Swarm overlay."""
import json,sys,time,socket,os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
from pathlib import Path
from urllib.request import Request,build_opener,ProxyHandler
from urllib.error import HTTPError

ROOT=Path('/pair/results')
LIMIT={'vm_count':1,'disk_bytes':16*1024**3,'ram_mib':2048,'cpu_mcpu':4000}
RESOURCE={'vm_count':1,'disk_bytes':4*1024**3,'ram_mib':512,'cpu_mcpu':1000}
API='http://192.168.64.1:8110'

def key(name):return (Path('/run/secrets')/name).read_text().strip()
def request(base,path,body=None,token=None):
    req=Request(base+path,data=None if body is None else json.dumps(body).encode(),headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'})
    try:r=build_opener(ProxyHandler({})).open(req,timeout=20)
    except HTTPError as e:r=e
    with r:return r.code,json.load(r)

def check_clean():
    code,snapshot=request(API,'/demo/snapshot',token=key('sv_key'))
    if code!=200 or snapshot['active_records']!=0 or any(v['name'].startswith('cw-demo-') for v in snapshot['inventory']):
        raise RuntimeError('Temporary VMs remain; accounting must not be reset')

def ready():
    until=time.monotonic()+80
    while True:
        try:
            addresses={v[4][0] for v in socket.getaddrinfo('tasks.pattern_sv',8000,family=socket.AF_INET,type=socket.SOCK_STREAM)}
            if len(addresses)!=int(os.environ['EXPECTED_SV_REPLICAS']):raise RuntimeError('SV replicas are changing')
            for address in addresses:
                code,result=request('http://'+address+':8000','/health/ready',token=key('sv_key'))
                if code!=200 or not result.get('ready') or result.get('backend')!='utm':raise RuntimeError('SV is not ready with UTM')
            return
        except Exception:
            if time.monotonic()>=until:raise
            time.sleep(2)

def protected():
    check_clean();ready()
    call('/lab/reset',{'limit':LIMIT,'mode':'protected','paused':True,'rate_limit':1000})
    def send(actor):
        body={'request_id':str(uuid4()),'project_id':'coursework','template_id':'base-vm','vcpu_count':1,'cpu_limit_mcpu':1000,'ram_mib':512,'disk_max_gib':4}
        code,data=request('http://pattern_sd:8000','/api/v1/vm-requests',body,key(actor+'_key'))
        return {'actor':actor,'request':body,'http_status':code,'response':data}
    with ThreadPoolExecutor(5) as pool:responses=list(pool.map(send,['user','attacker','attacker','attacker','attacker']))
    snap=call('/lab/snapshot')
    report={'requests':responses,'before_execution':snap,'quota':LIMIT}
    path=ROOT/'protected_admission.json';path.write_text(json.dumps(report,ensure_ascii=False,indent=2))
    if sorted(x['http_status'] for x in responses)!=[202,409,409,409,409]:raise RuntimeError('Expected one admission and four quota refusals')
    if any(x['response'].get('reason')!='quota_exceeded' for x in responses if x['http_status']==409):raise RuntimeError('A refusal was not caused by the quota')
    for budget in snap['budgets']:
        if budget['reserved']!=RESOURCE or any(budget['allocated'].values()):raise RuntimeError('Expected exactly one reservation before execution')
    check_clean()
    call('/lab/worker/resume',{})
    print('С паттерном: HTTP 202 — 1 заявка, HTTP 409 — 4 заявки. В СР зарезервирована 1 ВМ.',flush=True)
def call(path,body=None):
    req=Request('http://pattern_sr:8000'+path,data=None if body is None else json.dumps(body).encode(),headers={'Authorization':'Bearer '+key('admin_key'),'Content-Type':'application/json'})
    try:r=build_opener(ProxyHandler({})).open(req,timeout=20)
    except HTTPError as e:r=e
    with r:
        value=json.load(r)
        if r.code!=200:raise RuntimeError('SR control failed: '+str(r.code))
        return value

def main(action):
    ROOT.mkdir(exist_ok=True,parents=True);saved=ROOT/'original_ledger.json'
    if action=='capture':
        snap=call('/lab/snapshot')
        if snap['config']['mode']!='protected':raise RuntimeError('Restore protected mode before starting')
        if any(x['state'] in ('admitted','executing','unknown') for x in snap['requests']):raise RuntimeError('Pending earlier requests exist; finish the previous experiment first')
        if any(any(b[k].values()) for b in snap['budgets'] for k in ('allocated','reserved')):raise RuntimeError('The laboratory ledger is not empty; finish the previous experiment first')
        if saved.exists():raise RuntimeError('An earlier experiment needs cleanup')
        saved.write_text(json.dumps(snap,ensure_ascii=False,indent=2));saved.chmod(0o600)
        call('/lab/worker/pause',{})
    elif action=='protected':protected()
    elif action=='reset':
        check_clean()
        call('/lab/worker/pause',{})
        call('/lab/reset',{'limit':LIMIT,'mode':'protected','paused':True,'rate_limit':1000})
        snap=call('/lab/snapshot')
        if snap['requests'] or any(any(b[k].values()) for b in snap['budgets'] for k in ('allocated','reserved')):
            raise RuntimeError('The next phase must start with an empty resource ledger')
    elif action=='snapshot':print(json.dumps(call('/lab/snapshot'),ensure_ascii=False))
    elif action=='pause':
        call('/lab/worker/pause',{})
        (ROOT/'before_cleanup.json').write_text(json.dumps(call('/lab/snapshot'),ensure_ascii=False,indent=2))
    elif action=='check-clean':check_clean()
    elif action=='restore':
        if not saved.exists():return
        check_clean()
        old=json.loads(saved.read_text());budgets={x['scope']:x['limits'] for x in old['budgets']}
        call('/lab/reset',{'limit':budgets['server'],'project_limit':budgets['project:coursework'],'mode':'protected','paused':old['config']['paused'],'rate_limit':old['config']['rate_limit']})
        saved.rename(ROOT/'restored_ledger.json')
    else:raise ValueError('Unknown action')

if __name__=='__main__':main(sys.argv[1])
