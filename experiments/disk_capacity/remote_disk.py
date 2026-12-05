import json
import os
import re
import socket
import sys
import time
from pathlib import Path
from uuid import uuid4
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError
from protocol import LIMIT, RESOURCE, validate_admission

ROOT = Path('/disk/results')
SR = 'http://pattern_sr:8000'
SD = 'http://pattern_sd:8000'


def request(base, path, body=None, key='admin'):
    token=(Path('/run/secrets')/(key+'_key')).read_text().strip()
    req=Request(base+path, data=None if body is None else json.dumps(body).encode(),
                headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'})
    try:response=build_opener(ProxyHandler({})).open(req,timeout=20)
    except HTTPError as e:response=e
    with response:return response.code,json.load(response)


def call(path, body=None):
    code,data=request(SR,path,body)
    if code!=200:raise RuntimeError('SR control failed '+str(code)+': '+str(data)[:200])
    return data


def save(name,value):
    path=ROOT/name;tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2));os.replace(tmp,path)


def ready_replicas():
    count=int(os.environ['EXPECTED_SR_REPLICAS']);until=time.monotonic()+90
    while True:
        try:
            addresses=sorted({item[4][0]for item in socket.getaddrinfo('tasks.pattern_sr',8000,family=socket.AF_INET,type=socket.SOCK_STREAM)})
            if len(addresses)!=count:raise RuntimeError('SR replicas are still changing')
            for address in addresses:
                code,data=request('http://'+address+':8000','/health/ready')
                if code!=200 or data.get('ready')is not True:raise RuntimeError('An SR replica is not ready')
            return addresses
        except Exception:
            if time.monotonic()>=until:raise
            time.sleep(1)


def preflight(identity):
    old=json.loads((ROOT/'original.json').read_text())
    if old['id']!=identity:raise RuntimeError('Another experiment owns the preflight snapshot')
    checks=[]
    for mode in('count_only','protected'):
        for address in ready_replicas():
            base='http://'+address+':8000'
            code,data=request(base,'/lab/reset',{'limit':LIMIT,'mode':mode,'paused':True,'rate_limit':1000})
            if code!=200 or data.get('mode')!=mode or data.get('paused')is not True:
                raise RuntimeError('SR laboratory preflight failed before Windows measurement: '+str(code)+': '+str(data))
            checks.append({'replica':address,'mode':mode,'http_status':code,'paused':True})
    snapshot=call('/lab/snapshot')
    if snapshot['config']['mode']!='protected'or snapshot['config']['paused']is not True or snapshot['requests']or any(any(b[k].values())for b in snapshot['budgets']for k in('allocated','reserved')):
        raise RuntimeError('The preflight did not leave an empty protected ledger with SV paused')
    save('preflight.json',{'id':identity,'verified':True,'checks':checks,'requests_submitted':0,'snapshot':snapshot})


def main(action, identity):
    if not re.fullmatch(r'[a-z0-9_]{8,100}',identity):raise ValueError('Invalid identity')
    ROOT.mkdir(exist_ok=True,parents=True)
    saved=ROOT/'original.json'
    if action=='capture':
        if saved.exists():raise RuntimeError('An earlier disk experiment needs cleanup')
        snapshot=call('/lab/snapshot')
        if snapshot['config']['mode']!='protected' or snapshot['config']['blocked']:
            raise RuntimeError('Expected an unblocked protected laboratory')
        if snapshot['requests'] or any(any(b[k].values())for b in snapshot['budgets']for k in('allocated','reserved')):
            raise RuntimeError('Finish the earlier experiment first: the ledger is not empty')
        save('original.json',{'id':identity,'snapshot':snapshot})
        call('/lab/worker/pause',{})
    elif action=='restore':
        if not saved.exists():return
        old=json.loads(saved.read_text())
        if old['id']!=identity:raise RuntimeError('Another disk experiment owns this snapshot')
        current=call('/lab/snapshot')
        if any(any(b['allocated'].values())for b in current['budgets']) or any(r['state']not in('admitted','rejected')for r in current['requests']):
            raise RuntimeError('Unexpected SV execution: preserve ledger for inspection')
        limits={b['scope']:b['limits']for b in old['snapshot']['budgets']}
        c=old['snapshot']['config']
        call('/lab/reset',{'limit':limits['server'],'project_limit':limits['project:coursework'],
             'mode':c['mode'],'paused':c['paused'],'rate_limit':c['rate_limit']})
        restored=call('/lab/snapshot');save('restored.json',restored)
        if restored['budgets']!=old['snapshot']['budgets'] or restored['config']!=c or restored['requests']:
            raise RuntimeError('The original ledger settings were not restored')
        saved.rename(ROOT/'original_restored.json')
    elif action=='preflight':preflight(identity)
    elif action=='verify-restored':
        old=json.loads((ROOT/'original_restored.json').read_text())
        if old['id']!=identity:raise RuntimeError('Another experiment owns the restored snapshot')
        ready_replicas()
        restored=call('/lab/snapshot')
        if restored['budgets']!=old['snapshot']['budgets']or restored['config']!=old['snapshot']['config']or restored['requests']:
            raise RuntimeError('The restored ledger changed after the SR service restart')
        save('restored.json',restored)
    elif action in('without_pattern','protected','control'):
        if not saved.exists():raise RuntimeError('Capture is required')
        current=call('/lab/snapshot')
        if any(any(b['allocated'].values())for b in current['budgets']) or any(r['state']not in('admitted','rejected')for r in current['requests']):
            raise RuntimeError('Unexpected execution by SV')
        call('/lab/reset',{'limit':LIMIT,'mode':'count_only'if action=='without_pattern'else'protected',
                          'paused':True,'rate_limit':1000})
        responses=[]
        if action!='control':
            for actor in ('user','attacker'):
                body={'request_id':str(uuid4()),'project_id':'coursework','template_id':'base-vm',
                      'vcpu_count':1,'cpu_limit_mcpu':1000,'ram_mib':512,'disk_max_gib':1}
                code,result=request(SD,'/api/v1/vm-requests',body,actor)
                responses.append({'actor':actor,'request':body,'http_status':code,'response':result})
        data={'requests':responses,'snapshot':call('/lab/snapshot'),'scope':'Admission only; SV paused; raw disk files are written by the test client'}
        save(identity+'.json',data)
        if action!='control':validate_admission(data,action)
    else:raise ValueError('Unknown action')


if __name__=='__main__':main(*sys.argv[1:])
