"""Reversible SV override and demonstration runner. Run on mgr01."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE=Path(__file__).resolve().parent
RESULTS=HERE/'results'
SAVED=RESULTS/'original_sv_spec.json'
TARGET='/app/pattern/sv.py'
IMAGE='vm-pattern:swarm34'

def docker(*args,capture=False):
    result=subprocess.run(['sudo','docker',*args],check=True,text=True,
                          stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip() if capture else None

def spec():return json.loads(docker('service','inspect','pattern_sv',capture=True))[0]['Spec']

def run_driver(action):
    replicas=spec()['Mode']['Replicated']['Replicas']
    if replicas<1:raise RuntimeError('SV needs at least one replica')
    args=['run','--rm','--pull','never','--name','pattern-utm-demo-helper','-i']
    if sys.stdin.isatty():args+=['-t']
    args+=['--network','pattern_app','--user',str(os.getuid())+':'+str(os.getgid()),
           '--read-only','--tmpfs','/tmp:rw,noexec,nosuid,size=16m',
           '-e','PYTHONUNBUFFERED=1','-e','PYTHONDONTWRITEBYTECODE=1',
           '-e','EXPECTED_SV_REPLICAS='+str(replicas),
           '-v',str(HERE)+':/demo:ro',
           '-v',str(RESULTS)+':/demo/results',
           '-v',str(HERE.parent/'secrets')+':/run/secrets:ro',
           IMAGE,'python','/demo/driver.py',action]
    docker(*args)

def enable():
    current=spec()
    task=current['TaskTemplate']['ContainerSpec']
    if not SAVED.exists():
        if any(c.get('File',{}).get('Name')==TARGET for c in task.get('Configs',[])):
            raise RuntimeError('The SV module is already supplied by an external config; no change made')
        SAVED.write_text(json.dumps(current,indent=2));os.chmod(SAVED,0o600)
    digest=hashlib.sha256((HERE/'sv_utm.py').read_bytes()).hexdigest()
    name='pattern_sv_utm_demo_'+digest[:16]
    try:
        info=json.loads(docker('config','inspect',name,capture=True))[0]
        if info['Spec'].get('Labels',{}).get('cw-demo.sha256')!=digest:
            raise RuntimeError('An unrelated Docker config has the same name')
    except subprocess.CalledProcessError:
        docker('config','create','--label','cw-demo.kind=sv-utm',
               '--label','cw-demo.sha256='+digest,name,str(HERE/'sv_utm.py'))
    configs=task.get('Configs',[])
    same=any(c.get('ConfigName')==name and c.get('File',{}).get('Name')==TARGET for c in configs)
    args=['service','update','--detach=false','--no-resolve-image']
    if not same:
        if any(c.get('File',{}).get('Name')==TARGET for c in configs):
            raise RuntimeError('A different module override is active; restore it first')
        args+=['--config-add','source='+name+',target='+TARGET+',mode=0444']
    args+=['--env-add','API_BACKEND=utm','--env-add','API_URL=http://192.168.64.1:8099','pattern_sv']
    print('Подключение СВ к UTM. Проверки допуска СД и СР сохраняются.',flush=True)
    docker(*args)

def restore():
    if not SAVED.exists():
        print('Сохранённой конфигурации СВ нет. Изменения не выполняются.',flush=True)
        return
    # This first checks that the actual VM is gone. It never resets accounting
    # while an unaccounted real VM remains in the adapter or inventory.
    run_driver('restore')
    original=json.loads(SAVED.read_text())
    oldenv=dict(v.split('=',1) for v in original['TaskTemplate']['ContainerSpec'].get('Env',[]))
    current=spec()['TaskTemplate']['ContainerSpec']
    names=[]
    for config in current.get('Configs',[]):
        if config.get('File',{}).get('Name')==TARGET:
            name=config.get('ConfigName','')
            if not name.startswith('pattern_sv_utm_demo_'):raise RuntimeError('Refusing to remove an unrelated config')
            names.append(name)
    args=['service','update','--detach=false','--no-resolve-image']
    for name in names:args+=['--config-rm',name]
    for key in ('API_BACKEND','API_URL'):
        args+=['--env-add',key+'='+oldenv[key]] if key in oldenv else ['--env-rm',key]
    args+=['pattern_sv'];docker(*args)
    for name in names:docker('config','rm',name)
    SAVED.rename(RESULTS/('restored_sv_'+str(time.time_ns())+'.json'))
    print('Прежний исполнитель СВ восстановлен. Образы и число реплик сохранены.',flush=True)

def main():
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['run','pause','restore']);args=parser.parse_args()
    RESULTS.mkdir(parents=True,exist_ok=True);os.chmod(RESULTS,0o700)
    lock=(RESULTS/'manager.lock').open('a');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    if not (HERE.parent/'secrets/sv_key').is_file():raise RuntimeError('Place demo_utm inside ~/vm_pattern_swarm34')
    subprocess.run(['sudo','-v'],check=True)
    docker('image','inspect',IMAGE,capture=True)
    if args.action=='run':
        run_driver('capture');enable();run_driver('run')
    elif args.action=='pause':run_driver('pause')
    else:restore()

if __name__=='__main__':
    try:main()
    except (RuntimeError,subprocess.CalledProcessError,BlockingIOError) as error:
        print('ОСТАНОВЛЕНО:',str(error),file=sys.stderr)
        print('Сохранённые данные не удалены. Очистка: Cleanup-Demo.command.',file=sys.stderr)
        raise SystemExit(1)
