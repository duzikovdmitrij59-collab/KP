import fcntl
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys

HERE=Path(__file__).resolve().parent
RESULTS=HERE/'results'
SAVED=RESULTS/'original_sr_service.json'
SERVICE='pattern_sr'
FLAG='ALLOW_UNSAFE_BASELINE'


def atomic(path,value):
    temporary=path.with_suffix('.tmp');temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2))
    temporary.chmod(0o600);os.replace(temporary,path)


def docker(*args,capture=False):
    result=subprocess.run(['sudo','docker',*args],check=True,text=True,stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip()if capture else None


def spec():
    return json.loads(docker('service','inspect',SERVICE,capture=True))[0]['Spec']


def environment(service):
    values=service['TaskTemplate']['ContainerSpec'].get('Env',[])
    result={value.split('=',1)[0]:value.split('=',1)[1]for value in values}
    if len(result)!=len(values):raise RuntimeError('Duplicate SR environment keys; no changes made')
    return result


def normalized(service):
    value=copy.deepcopy(service)
    value['TaskTemplate']['ContainerSpec']['Env']=sorted(value['TaskTemplate']['ContainerSpec'].get('Env',[]))
    return value


def lab_replicas(service):
    env=environment(service)
    if env.get('LAB_MODE','false').lower()!='true' or env.get('API_BACKEND','model')!='model':
        raise RuntimeError('This storage experiment requires the existing model laboratory: LAB_MODE=true and API_BACKEND=model')
    replicas=service.get('Mode',{}).get('Replicated',{}).get('Replicas',0)
    if type(replicas)is not int or not 1<=replicas<=10:raise RuntimeError('Expected 1-10 replicated SR tasks')
    return replicas


def driver(action,identity,replicas):
    docker('run','--rm','--pull','never','--network','pattern_app',
        '--user',str(os.getuid())+':'+str(os.getgid()),'--read-only','--tmpfs','/tmp:rw,noexec,nosuid,size=16m',
        '-e','PYTHONDONTWRITEBYTECODE=1','-e','EXPECTED_SR_REPLICAS='+str(replicas),'-v',str(HERE)+':/disk:ro',
        '-v',str(RESULTS)+':/disk/results','-v',str(HERE.parent/'secrets')+':/run/secrets:ro',
        'vm-pattern:swarm34','python','/disk/remote_disk.py',action,identity)


def setup(identity):
    if SAVED.exists():raise RuntimeError('An earlier SR service override needs Cleanup-Disk.command')
    old=spec();replicas=lab_replicas(old)
    atomic(SAVED,{'id':identity,'spec':old})
    driver('capture',identity,replicas)
    desired=copy.deepcopy(old)
    env=environment(old);env[FLAG]='true'
    desired['TaskTemplate']['ContainerSpec']['Env']=[key+'='+value for key,value in env.items()]
    if environment(old).get(FLAG)!='true':
        docker('service','update','--detach=false','--no-resolve-image','--env-add',FLAG+'=true',SERVICE)
    current=spec()
    if normalized(current)!=normalized(desired):raise RuntimeError('SR service differs from the intended single-flag laboratory change')
    driver('preflight',identity,replicas)
    atomic(RESULTS/'service_setup.json',{'id':identity,'verified':True,'flag':FLAG,
        'original_value':environment(old).get(FLAG),'temporary_value':'true',
        'image':old['TaskTemplate']['ContainerSpec']['Image'],'replicas':replicas,
        'only_flag_changed':True})


def restore(identity):
    saved=json.loads(SAVED.read_text())if SAVED.exists()else None
    if saved and saved['id']!=identity:raise RuntimeError('Another disk experiment owns the SR service snapshot')
    current=spec();replicas=lab_replicas(current)
    ledger_captured=False
    for path in(RESULTS/'original.json',RESULTS/'original_restored.json'):
        if path.exists()and json.loads(path.read_text()).get('id')==identity:ledger_captured=True
    ledger_error=None
    try:driver('restore',identity,replicas)
    except Exception as error:
        if not saved:raise
        ledger_error=error
    if saved:
        old=saved['spec'];oldenv=environment(old)
        if environment(current).get(FLAG)!=oldenv.get(FLAG):
            args=['service','update','--detach=false','--no-resolve-image']
            args+=['--env-add',FLAG+'='+oldenv[FLAG]]if FLAG in oldenv else['--env-rm',FLAG]
            docker(*args,SERVICE)
        restored=spec()
        if normalized(restored)!=normalized(old):raise RuntimeError('The original SR service specification was not restored; its snapshot has been retained')
        if ledger_error is not None:
            raise RuntimeError('The SR comparison flag was restored, but the ledger needs inspection: '+str(ledger_error))from ledger_error
        if ledger_captured:driver('verify-restored',identity,lab_replicas(restored))
        atomic(RESULTS/'service_restored.json',{'id':identity,'verified':True,'flag':FLAG,
            'restored_value':environment(restored).get(FLAG),'image':restored['TaskTemplate']['ContainerSpec']['Image'],
            'replicas':lab_replicas(restored),'service_spec_restored':True,'ledger_not_captured':not ledger_captured})
        SAVED.rename(RESULTS/('restored_sr_service_'+identity+'.json'))


def main(action,identity):
    if action not in('capture','restore','without_pattern','protected','control') or not re.fullmatch(r'[a-z0-9_]{8,100}',identity):
        raise ValueError('Invalid action or identity')
    RESULTS.mkdir(exist_ok=True);RESULTS.chmod(0o700)
    lock=(RESULTS/'manager.lock').open('a');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    subprocess.run(['sudo','-v'],check=True)
    if action=='capture':setup(identity)
    elif action=='restore':restore(identity)
    else:
        if not SAVED.exists():raise RuntimeError('Capture and laboratory preflight must complete before measurement')
        saved=json.loads(SAVED.read_text())
        if not identity.endswith('_'+saved['id']):raise RuntimeError('The phase does not belong to this disk experiment')
        current=spec();replicas=lab_replicas(current)
        if environment(current).get(FLAG)!='true':raise RuntimeError('The laboratory comparison flag changed during the series')
        driver(action,identity,replicas)


if __name__=='__main__':main(*sys.argv[1:])
