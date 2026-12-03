"""Run real PostgreSQL and four HTTP processes without Docker (Linux/macOS)."""
import argparse
import json
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
RUN=ROOT/".run"
RUN.mkdir(exist_ok=True)
CONFIG=RUN/"private.json"


def configuration():
    if CONFIG.exists():
        return json.loads(CONFIG.read_text())
    cfg={name:secrets.token_urlsafe(32) for name in
         ["USER_KEY","ATTACKER_KEY","SD_KEY","SV_KEY","ADMIN_KEY","DB_PASSWORD","OWNER_PASSWORD"]}
    cfg.update(SR_URL="http://127.0.0.1:8811",SD_URL="http://127.0.0.1:8812",
               API_URL="http://127.0.0.1:8814",SV_URL="http://127.0.0.1:8813",
               LAB_MODE="true",ALLOW_UNSAFE_BASELINE="true",API_BACKEND="model",
               MODEL_DB=str(RUN/"model.sqlite3"),LOCAL_CONTROL="true")
    cfg["DATABASE_URL"]="postgresql://pattern_app:"+cfg["DB_PASSWORD"]+"@127.0.0.1:55432/pattern"
    CONFIG.write_text(json.dumps(cfg))
    CONFIG.chmod(0o600)
    return cfg


def pg_bin():
    candidate=Path(os.environ.get("PG_BIN",str(ROOT/".pg_runtime/usr/lib/postgresql/17/bin")))
    if not (candidate/"pg_ctl").exists():
        raise SystemExit("Set PG_BIN to the directory containing initdb, postgres and pg_ctl.")
    return candidate


def db_start():
    cfg=configuration()
    pg=pg_bin()
    data=RUN/"pgdata"
    if not (data/"PG_VERSION").exists():
        pw=RUN/"owner-password"
        pw.write_text(cfg["OWNER_PASSWORD"])
        pw.chmod(0o600)
        cmd=[str(pg/"initdb"),"-D",str(data),"--username=lab_owner","--pwfile="+str(pw),
             "--auth-host=scram-sha-256","--auth-local=trust","--no-locale","-E","UTF8"]
        share=ROOT/".pg_runtime/usr/share/postgresql/17"
        if share.exists():
            cmd.extend(["-L",str(share)])
        subprocess.run(cmd,check=True,stdout=subprocess.DEVNULL)
        with (data/"postgresql.conf").open("a") as f:
            f.write("\nlisten_addresses='127.0.0.1'\nport=55432\nshared_buffers='64MB'\nmax_connections=100\njit=off\nunix_socket_directories=''\n")
    # Some disposable environments use a new PID/network namespace per command.
    # Do not mistake a reused PID for our PostgreSQL postmaster.
    marker=data/"postmaster.pid"
    if marker.exists() and Path('/proc').exists():
        pid=marker.read_text().splitlines()[0]
        proc=Path('/proc')/pid/'cmdline'
        command=proc.read_bytes() if proc.exists() else b''
        if b'postgres' not in command or str(data).encode() not in command:
            marker.unlink()
    status=subprocess.run([str(pg/"pg_ctl"),"-D",str(data),"status"],capture_output=True)
    if status.returncode:
        subprocess.run([str(pg/"pg_ctl"),"-D",str(data),"-l",str(RUN/"postgres.log"),"-w","start"],check=True,stdout=subprocess.DEVNULL)
    import psycopg
    from psycopg import sql
    with psycopg.connect(host="127.0.0.1",port=55432,dbname="postgres",user="lab_owner",password=cfg["OWNER_PASSWORD"],autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_roles WHERE rolname='pattern_app'").fetchone():
            c.execute(sql.SQL("CREATE ROLE pattern_app LOGIN PASSWORD {}").format(sql.Literal(cfg["DB_PASSWORD"])))
        if not c.execute("SELECT 1 FROM pg_database WHERE datname='pattern'").fetchone():
            c.execute("CREATE DATABASE pattern OWNER pattern_app")


def db_stop():
    subprocess.run([str(pg_bin()/"pg_ctl"),"-D",str(RUN/"pgdata"),"-m","fast","-w","stop"],check=True,stdout=subprocess.DEVNULL)


def start(role):
    cfg=configuration()
    pidfile=RUN/(role+".pid")
    ports={"sr":8811,"sd":8812,"sv":8813,"model_api":8814}
    if pidfile.exists():
        try:
            response=httpx.get(f"http://127.0.0.1:{ports[role]}/health/live",trust_env=False,timeout=.5)
            if response.status_code==200:
                return
        except httpx.HTTPError:
            pass
    private_names={"USER_KEY","ATTACKER_KEY","SD_KEY","SV_KEY","ADMIN_KEY","DATABASE_URL","DB_PASSWORD","OWNER_PASSWORD"}
    allowed={"sd":{"USER_KEY","ATTACKER_KEY","SD_KEY"},"sr":{"SD_KEY","SV_KEY","ADMIN_KEY","DATABASE_URL"},
             "sv":{"SV_KEY"},"model_api":{"SV_KEY","ADMIN_KEY"}}[role]
    role_cfg={k:v for k,v in cfg.items() if k not in private_names or k in allowed}
    with (RUN/(role+".log")).open("ab") as log:
        p=subprocess.Popen([sys.executable,"-m","uvicorn",f"pattern.{role}:app","--host","127.0.0.1","--port",str(ports[role]),"--no-access-log"],
                           cwd=ROOT,env=os.environ|role_cfg,stdout=log,stderr=log,start_new_session=True)
    pidfile.write_text(str(p.pid))
    deadline=time.monotonic()+25
    while time.monotonic()<deadline:
        if p.poll() is not None:
            raise SystemExit(f"{role} stopped; see .run/{role}.log")
        try:
            if httpx.get(f"http://127.0.0.1:{ports[role]}/health/live",trust_env=False,timeout=1).status_code==200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(.1)
    raise SystemExit(f"{role} startup timeout")


def stop(role):
    pidfile=RUN/(role+".pid")
    if pidfile.exists():
        pid=int(pidfile.read_text())
        command=Path(f"/proc/{pid}/cmdline")
        if command.exists() and (f"pattern.{role}:app").encode() not in command.read_bytes():
            pidfile.unlink()
            return
        try:
            os.kill(pid,signal.SIGTERM)
            deadline=time.monotonic()+4
            while time.monotonic()<deadline:
                if Path(f"/proc/{pid}/stat").exists() and Path(f"/proc/{pid}/stat").read_text().split()[2]=="Z":
                    break
                try:
                    os.kill(pid,0)
                except ProcessLookupError:
                    break
                time.sleep(.1)
        except ProcessLookupError:
            pass
        pidfile.unlink()


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("action",choices=["up","down","status","restart","db-stop","db-start"])
    parser.add_argument("role",nargs="?",choices=["sd","sr","sv","model_api"])
    args=parser.parse_args()
    if args.action=="up":
        db_start()
        for role in ("model_api","sr","sd","sv"):
            start(role)
        print("Started: PostgreSQL + SD/SR/SV + API model. No real VMs. SD: http://127.0.0.1:8812/docs")
    elif args.action=="down":
        for role in ("sv","sd","sr","model_api"):
            stop(role)
        db_stop()
        print("Stopped; database and logs retained.")
    elif args.action=="restart":
        if not args.role:
            raise SystemExit("Specify a role")
        stop(args.role)
        start(args.role)
        print("Restarted",args.role)
    elif args.action=="db-stop":
        db_stop()
    elif args.action=="db-start":
        db_start()
    else:
        for role,port in (("sr",8811),("sd",8812),("sv",8813),("model_api",8814)):
            try:
                r=httpx.get(f"http://127.0.0.1:{port}/health/live",timeout=1,trust_env=False)
                print(role,r.status_code,r.json())
            except httpx.HTTPError:
                print(role,"unavailable")
