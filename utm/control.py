"""macOS launchers. Uses SSH; never displays or embeds credentials."""
import argparse
import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import Request,build_opener,ProxyHandler

from bridge import Adapter,UTM,STATE,TEMPLATE,BIND,PORT,bundle_uuid,serve,atomic

HERE=Path(__file__).resolve().parent
MANAGER='dmitry@192.168.64.4'
REMOTE='vm_pattern_swarm34/demo_utm'
FILES=('manager.sh','manager.py','driver.py','sv_utm.py')

def check(condition,message):
    if not condition:raise RuntimeError(message)

def connection_options():
    saved=STATE/'ssh-socket.txt'
    path=Path(saved.read_text().strip()) if saved.exists() else None
    valid=path and path.parent.is_dir() and path.parent.parent==Path('/tmp')
    if valid:
        stat=path.parent.stat();valid=stat.st_uid==os.getuid() and stat.st_mode&0o077==0
    if not valid:
        path=Path(tempfile.mkdtemp(prefix='cw-utm-',dir='/tmp'))/'ssh.sock'
        saved.write_text(str(path));os.chmod(saved,0o600)
    return ['-o','ConnectTimeout=10','-o','ControlMaster=auto','-o','ControlPersist=600',
            '-o','ControlPath='+str(path)]

def ssh(command,tty=False):
    args=['ssh',*connection_options(),'-o','ServerAliveInterval=15',
          '-o','ServerAliveCountMax=3']
    if tty:args+=['-t']
    subprocess.run([*args,MANAGER,command],check=True)

def scp(*args):subprocess.run(['scp',*connection_options(),*map(str,args)],check=True)

def preflight():
    check(Path('/Applications/UTM.app/Contents/MacOS/utmctl').is_file(),'Не найдено приложение /Applications/UTM.app')
    check(shutil.which('ssh') and shutil.which('scp'),'Нужны штатные ssh и scp macOS')
    probe=socket.socket()
    try:probe.bind((BIND,PORT))
    except OSError as error:raise RuntimeError('Адрес '+BIND+':'+str(PORT)+' недоступен или адаптер уже запущен') from error
    finally:probe.close()
    utm=UTM()
    try:utm.bundle(TEMPLATE)
    except RuntimeError:
        print('UTM → правая кнопка по cw-template → Показать в Finder.',flush=True)
        value=input('Перетащите файл cw-template.utm сюда и нажмите Enter: ').strip()
        tokens=shlex.split(value)
        check(len(tokens)==1,'Нужен один путь к файлу .utm')
        path=Path(tokens[0]).expanduser().resolve()
        check(bundle_uuid(path)==TEMPLATE,'UUID выбранного файла не совпадает с cw-template')
        saved=STATE/'template-path.txt';saved.write_text(str(path));os.chmod(saved,0o600)
    return Adapter().ready()

def connect():
    preflight()
    print('Подготовка на mgr01. SSH спросит пароль пользователя dmitry.',flush=True)
    ssh('mkdir -p "$HOME/'+REMOTE+'"')
    scp(*(HERE/name for name in FILES),MANAGER+':'+REMOTE+'/')
    temporary=STATE/'sv_key.new'
    try:
        # A local path argument is kept separate from shell text. No key is printed.
        scp(MANAGER+':vm_pattern_swarm34/secrets/sv_key',temporary)
        os.chmod(temporary,0o600)
        key=temporary.read_text().strip()
        check(len(key)>=24,'В файле sv_key нет действующего служебного ключа')
        temporary.replace(STATE/'sv_key')
    finally:
        if temporary.exists():temporary.unlink()
    print('Адаптер готовится к работе. Оставьте это окно открытым.',flush=True)
    serve()

def api(path,body=None,timeout=10):
    key=(STATE/'sv_key').read_text().strip()
    raw=None if body is None else json.dumps(body).encode()
    req=Request(f'http://{BIND}:{PORT}'+path,data=raw,
                headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'})
    with build_opener(ProxyHandler({})).open(req,timeout=timeout) as response:
        return json.load(response)

def collect():
    destination=STATE/'reports'/time.strftime('%Y%m%dT%H%M%SZ',time.gmtime())
    destination.mkdir(parents=True,exist_ok=True)
    try:
        scp('-r',MANAGER+':'+REMOTE+'/results/demo_*',destination)
        for name in ('preflight.json','events.jsonl','cleanup.json'):
            source=STATE/name
            if source.is_file():shutil.copy2(source,destination/name)
        atomic(destination/'utm_snapshot.json',api('/demo/snapshot'))
        print('Протоколы сохранены:',destination,flush=True)
    except subprocess.CalledProcessError:
        print('Копирование протоколов не завершилось. Они остались на mgr01 в '+REMOTE+'/results.',flush=True)

def run():
    check(api('/health/ready').get('ready') is True,'Сначала запустите Start-Bridge.command')
    print('Будет сохранён снимок прежних тестов и заново подготовлен их учёт в СР.',flush=True)
    print('Старые JSON-протоколы сохранятся. После опыта Cleanup-Demo вернёт исходные квоты.',flush=True)
    try:ssh('bash "$HOME/'+REMOTE+'/manager.sh" run',tty=True)
    finally:collect()

def cleanup():
    check(api('/health/ready').get('ready') is True,'Для очистки оставьте Start-Bridge.command запущенным')
    ssh('bash "$HOME/'+REMOTE+'/manager.sh" pause',tty=True)
    result=api('/demo/cleanup',{},timeout=90)
    atomic(STATE/'cleanup.json',result)
    print('Удалены только копии, зарегистрированные этим адаптером:',result['deleted'],flush=True)
    ssh('bash "$HOME/'+REMOTE+'/manager.sh" restore',tty=True)
    collect()
    print('Очистка завершена. Теперь можно закрыть адаптер сочетанием Ctrl+C.',flush=True)

def watch():
    print('Список ВМ UTM. Остановка просмотра: Ctrl+C.',flush=True)
    while True:
        print('\n'+time.strftime('%H:%M:%S'),flush=True)
        subprocess.run(['/Applications/UTM.app/Contents/MacOS/utmctl','list'],check=True)
        time.sleep(2)

def main():
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['start','run','cleanup','watch']);args=parser.parse_args()
    check(platform.system()=='Darwin','Эти команды запускаются в терминале macOS')
    STATE.mkdir(parents=True,exist_ok=True);os.chmod(STATE,0o700)
    {'start':connect,'run':run,'cleanup':cleanup,'watch':watch}[args.action]()

if __name__=='__main__':
    try:main()
    except KeyboardInterrupt:print('\nОстановлено. Созданные объекты остаются в журнале адаптера.')
    except Exception as error:
        print('ОСТАНОВЛЕНО:',str(error),file=sys.stderr)
        print('Не запускайте создание повторно при неизвестном результате. Сначала сохраните вывод и выполните контролируемую очистку.',file=sys.stderr)
        raise SystemExit(1)
