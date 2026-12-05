"""Temporary SV configuration, preserving its image and replica count."""
import json,subprocess,sys,hashlib,os,fcntl,time
from pathlib import Path

HERE=Path(__file__).resolve().parent
RESULTS=HERE/'results'
SAVED=RESULTS/'original_sv.json'
TARGET='/app/pattern/sv.py'
URL='http://192.168.64.1:8110'

def docker(*args,capture=False):
    r=subprocess.run(['sudo','docker',*args],check=True,text=True,stdout=subprocess.PIPE if capture else None)
    return r.stdout.strip() if capture else None
def spec():return json.loads(docker('service','inspect','pattern_sv',capture=True))[0]['Spec']
def driver(action):
    replicas=spec().get('Mode',{}).get('Replicated',{}).get('Replicas',0)
    if not 1<=replicas<=10:raise RuntimeError('Expected a replicated SV service')
    docker('run','--rm','--pull','never','--network','pattern_app','--user',str(os.getuid())+':'+str(os.getgid()),'--read-only','--tmpfs','/tmp:rw,noexec,nosuid,size=16m','-e','PYTHONDONTWRITEBYTECODE=1','-e','EXPECTED_SV_REPLICAS='+str(replicas),'-v',str(HERE)+':/pair:ro','-v',str(RESULTS)+':/pair/results','-v',str(HERE.parent/'secrets')+':/run/secrets:ro','vm-pattern:swarm34','python','/pair/remote_driver.py',action)

def setup():
    current=spec();task=current['TaskTemplate']['ContainerSpec']
    if SAVED.exists():raise RuntimeError('Earlier override needs cleanup')
    if any(x.get('File',{}).get('Name')==TARGET for x in task.get('Configs',[])):raise RuntimeError('Another SV override is active')
    prior=[RESULTS/name for name in ('protected_admission.json','before_cleanup.json','restored_ledger.json','restored_sv.json') if (RESULTS/name).exists()]
    if prior:
        history=RESULTS/'history'/str(time.time_ns());history.mkdir(parents=True)
        for path in prior:path.rename(history/path.name)
    SAVED.write_text(json.dumps(current,indent=2));SAVED.chmod(0o600)
    driver('capture')
    digest=hashlib.sha256((HERE/'sv_utm.py').read_bytes()).hexdigest()
    name='cw_availability_sv_'+digest[:16]
    try:
        found=json.loads(docker('config','inspect',name,capture=True))[0]
        if found['Spec'].get('Labels',{}).get('cw-availability.sha256')!=digest:raise RuntimeError('Config ownership mismatch')
    except subprocess.CalledProcessError:
        docker('config','create','--label','cw-availability.sha256='+digest,name,str(HERE/'sv_utm.py'))
    docker('service','update','--detach=false','--no-resolve-image','--config-add','source='+name+',target='+TARGET+',mode=0444','--env-add','API_BACKEND=utm','--env-add','API_URL='+URL,'pattern_sv')

def restore():
    driver('check-clean')
    if not SAVED.exists():
        driver('restore');return
    old=json.loads(SAVED.read_text());oldenv=dict(v.split('=',1) for v in old['TaskTemplate']['ContainerSpec'].get('Env',[]))
    current=spec()['TaskTemplate']['ContainerSpec'];names=[]
    for config in current.get('Configs',[]):
        if config.get('File',{}).get('Name')==TARGET:
            name=config.get('ConfigName','')
            if not name.startswith('cw_availability_sv_'):raise RuntimeError('Unrelated SV override')
            names.append(name)
    args=['service','update','--detach=false','--no-resolve-image']
    for name in names:args+=['--config-rm',name]
    for name in ['API_BACKEND','API_URL']:
        args+=['--env-add',name+'='+oldenv[name]] if name in oldenv else ['--env-rm',name]
    docker(*args,'pattern_sv')
    driver('restore')
    for name in names:docker('config','rm',name)
    SAVED.rename(RESULTS/'restored_sv.json')

if __name__=='__main__':
    RESULTS.mkdir(exist_ok=True);RESULTS.chmod(0o700)
    lock=(RESULTS/'manager.lock').open('a');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    subprocess.run(['sudo','-v'],check=True)
    action=sys.argv[1]
    if action=='setup':setup()
    elif action=='restore':restore()
    elif action in ['protected','snapshot','pause','reset']:driver(action)
    else:raise ValueError('Unknown action')
