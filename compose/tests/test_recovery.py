import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from test_scenarios import request,server

ROOT=Path(__file__).resolve().parents[1]


def control(action,role=None):
    cmd=[sys.executable,str(ROOT/"tools/local_lab.py"),action]
    if role:
        cmd.append(role)
    subprocess.run(cmd,check=True,capture_output=True)


def local_only(lab):
    if lab.cfg.get("LOCAL_CONTROL")!="true":
        pytest.skip("Process restart/DB stop test uses the local process runner")


def test_worker_restart_preserves_unknown(lab):
    local_only(lab)
    lab.reset(fault="lookup_unavailable")
    lab.submit(request())
    lab.call("SR","POST","/lab/worker/resume").raise_for_status()
    before=lab.wait(lambda s:s["requests"][0]["state"]=="unknown")
    control("restart","sv")
    after=lab.wait(lambda s:s["requests"][0]["state"]=="unknown")
    assert server(before)["reserved"]==server(after)["reserved"]
    assert lab.api()["attempts"][0]["calls"]==1
    lab.call("API","POST","/lab/fault",json={"fault":"none"}).raise_for_status()
    done=lab.wait(lambda s:s["requests"][0]["state"]=="completed")
    assert lab.api()["attempts"][0]["calls"]==1
    lab.save("worker_restart",{"before":before,"after":after,"complete":done,"api":lab.api()})


def test_database_outage_fails_closed(lab):
    local_only(lab)
    lab.reset()
    first=lab.submit(request())
    before=lab.snapshot()
    try:
        control("db-stop")
        result=lab.submit(request())
        assert result["http_status"]==503
        assert lab.call("SR","GET","/health/ready",key=None).status_code==503
        assert not lab.api()["attempts"]
    finally:
        control("db-start")
    after=lab.snapshot()
    assert server(after)["reserved"]==server(before)["reserved"]
    assert len(after["requests"])==1
    lab.save("database_outage",{"http_status":result["http_status"],"before":before,"after":after})


def test_stale_worker_completion_is_rejected(lab):
    lab.reset()
    # Pause the actual worker before manually exercising the lease protocol.
    control_local=lab.cfg.get("LOCAL_CONTROL")=="true"
    if not control_local:
        pytest.skip("Lease protocol isolation uses local process control")
    from tools.local_lab import stop,start
    stop("sv")
    try:
        # Reset again: no active execution is left when the test owns the queue.
        lab.reset()
        lab.submit(request())
        lab.call("SR","POST","/lab/worker/resume").raise_for_status()
        a=lab.call("SR","POST","/internal/claim",key="SV_KEY").json()["job"]
        assert a
        time.sleep(3.1)
        b=lab.call("SR","POST","/internal/claim",key="SV_KEY").json()["job"]
        assert b and b["reconcile"] and b["attempt_id"]!=a["attempt_id"]
        r=lab.call("SR","POST","/internal/finish",key="SV_KEY",json={"operation_id":a["operation_id"],
                   "attempt_id":a["attempt_id"],"outcome":"failed_clean"})
        assert r.status_code==409
        assert server(lab.snapshot())["reserved"]["vm_count"]==1
        lab.call("SR","POST","/internal/finish",key="SV_KEY",json={"operation_id":b["operation_id"],
                 "attempt_id":b["attempt_id"],"outcome":"unknown"}).raise_for_status()
        lab.save("stale_worker_fenced",{"stale_response":409,"reserve_retained":True})
    finally:
        start("sv")
