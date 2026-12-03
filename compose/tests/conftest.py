import json
import os
import platform
import sys
import time
from datetime import datetime,timezone
from pathlib import Path

import httpx
import pytest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


class Lab:
    def __init__(self):
        private=ROOT/".run/private.json"
        if private.exists() and os.environ.get("TEST_COMPOSE")!="true":
            self.cfg=json.loads(private.read_text())
        else:
            env={}
            if (ROOT/".env").exists():
                env=dict(line.split("=",1) for line in (ROOT/".env").read_text().splitlines() if "=" in line)
            self.cfg=env|dict(os.environ)|{"SR_URL":"http://127.0.0.1:8801","SD_URL":"http://127.0.0.1:8800",
                                         "SV_URL":"http://127.0.0.1:8802","API_URL":"http://127.0.0.1:8803"}
        self.client=httpx.Client(timeout=15,trust_env=False,limits=httpx.Limits(max_connections=50,max_keepalive_connections=30))
        self.records=[]

    def call(self,role,method,path,key="ADMIN_KEY",**kwargs):
        auth={"Authorization":"Bearer "+self.cfg[key]} if key else {}
        return self.client.request(method,self.cfg[role+"_URL"]+path,headers=auth,**kwargs)

    def snapshot(self):
        r=self.call("SR","GET","/lab/snapshot")
        r.raise_for_status()
        return r.json()

    def api(self):
        r=self.call("API","GET","/lab/snapshot")
        r.raise_for_status()
        return r.json()

    def wait(self,predicate,timeout=15):
        deadline=time.monotonic()+timeout
        last=None
        while time.monotonic()<deadline:
            last=self.snapshot()
            if predicate(last):
                return last
            time.sleep(.05)
        raise AssertionError("State timeout: "+json.dumps(last,ensure_ascii=False))

    def reset(self,limit=None,mode="protected",fault="none",project_limit=None,rate_limit=1000):
        self.call("SR","POST","/lab/worker/pause").raise_for_status()
        self.wait(lambda s:not any(r["state"]=="executing" for r in s["requests"]))
        if limit is None:
            limit={"vm_count":3,"disk_bytes":40*1024**3,"ram_mib":1536,"cpu_mcpu":3000}
        self.call("SR","POST","/lab/reset",json={"limit":limit,"project_limit":project_limit,
                 "mode":mode,"paused":True,"rate_limit":rate_limit}).raise_for_status()
        self.call("API","POST","/lab/reset",json={"fault":fault}).raise_for_status()

    def submit(self,payload,actor="USER_KEY"):
        start=time.perf_counter()
        r=self.call("SD","POST","/api/v1/vm-requests",key=actor,json=payload)
        return {"http_status":r.status_code,"response":r.json(),"client_ms":(time.perf_counter()-start)*1000,
                "actor":"user" if actor=="USER_KEY" else "adversary","request_id":payload.get("request_id")}

    def resume_done(self,count):
        self.call("SR","POST","/lab/worker/resume").raise_for_status()
        return self.wait(lambda s:sum(r["state"]=="completed" for r in s["requests"])==count)

    def save(self,name,detail):
        self.records.append({"case":name,"recorded_at":datetime.now(timezone.utc).isoformat(),**detail})


@pytest.fixture(scope="session")
def lab():
    obj=Lab()
    obj.call("SR","GET","/health/ready",key=None).raise_for_status()
    started=datetime.now(timezone.utc).isoformat()
    yield obj
    out=ROOT/"results"
    out.mkdir(exist_ok=True)
    data={"started_at":started,"finished_at":datetime.now(timezone.utc).isoformat(),
          "evidence_scope":"HTTP microservices + real PostgreSQL; API is a persistent model; no real VMs or Visual Studio measurements",
          "python":sys.version,"platform":platform.platform(),"postgres_version":obj.snapshot()["postgres_version"],
          "records":obj.records}
    (out/"logic_results.json").write_text(json.dumps(data,ensure_ascii=False,indent=2))
    obj.client.close()
