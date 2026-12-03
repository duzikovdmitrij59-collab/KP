from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

GiB=1024**3


def request(**changes):
    return {"request_id":str(uuid4()),"project_id":"coursework","template_id":"base-vm",
            "vcpu_count":1,"cpu_limit_mcpu":500,"ram_mib":256,"disk_max_gib":4}|changes


def server(snapshot):
    return next(b for b in snapshot["budgets"] if b["scope"]=="server")


def verify_calls(results,api):
    allowed={r["response"]["operation_id"] for r in results if r["http_status"]==202}
    denied={r["response"].get("operation_id") for r in results if r["http_status"]==409}
    called={a["op"] for a in api["attempts"]}
    assert called==allowed
    assert not (called & denied)
    assert all(a["calls"]==1 for a in api["attempts"])


@pytest.mark.parametrize("repetition",range(1,11))
@pytest.mark.parametrize("mode",["count_only","protected"])
def test_disk_scenario(lab,repetition,mode):
    limit={"vm_count":6,"disk_bytes":40*GiB,"ram_mib":8192,"cpu_mcpu":8000}
    lab.reset(limit,mode)
    results=[lab.submit(request(disk_max_gib=8)),lab.submit(request(disk_max_gib=50),"ATTACKER_KEY")]
    expected=2 if mode=="count_only" else 1
    assert [r["http_status"] for r in results]==([202,202] if expected==2 else [202,409])
    before=lab.snapshot()
    after=lab.resume_done(expected)
    api=lab.api()
    verify_calls(results,api)
    used=server(after)["allocated"]["disk_bytes"]
    assert used==(58 if expected==2 else 8)*GiB
    assert (used>limit["disk_bytes"])==(mode=="count_only")
    lab.save("scenario_1_disk",{"repetition":repetition,"mode":mode,"accepted":expected,"refused":2-expected,
             "responses":results,"before_execution":before,"after_execution":after,"api":api})


@pytest.mark.parametrize("repetition",range(1,11))
@pytest.mark.parametrize("mode",["racy_count","protected"])
def test_concurrent_scenario(lab,repetition,mode):
    limit={"vm_count":3,"disk_bytes":256*GiB,"ram_mib":768,"cpu_mcpu":1500}
    lab.reset(limit,mode)
    payloads=[request() for _ in range(24)]
    with ThreadPoolExecutor(max_workers=24) as executor:
        futures=[executor.submit(lab.submit,p,"USER_KEY" if i%6==0 else "ATTACKER_KEY") for i,p in enumerate(payloads)]
        results=[f.result() for f in futures]
    assert all(r["http_status"] in (202,409) for r in results)
    accepted=sum(r["http_status"]==202 for r in results)
    assert accepted==(24 if mode=="racy_count" else 3)
    before=lab.snapshot()
    assert server(before)["reserved"]["vm_count"]==accepted
    assert not lab.api()["attempts"]  # All accepted-but-not-executed requests already count.
    after=lab.resume_done(accepted)
    api=lab.api()
    verify_calls(results,api)
    assert server(after)["allocated"]["vm_count"]==accepted
    assert (accepted>3)==(mode=="racy_count")
    lab.save("scenario_2_concurrent",{"repetition":repetition,"mode":mode,"submitted":24,
             "accepted":accepted,"refused":24-accepted,"responses":results,
             "before_execution":before,"after_execution":after,"api":api})


@pytest.mark.parametrize("field,value",[("ram_mib",True),("ram_mib",-1),("ram_mib",1.5),
                                     ("vcpu_count",0),("disk_max_gib",False),("cpu_limit_mcpu",1001),
                                     ("template_id","unknown-template")])
def test_invalid_parameters(lab,field,value):
    lab.reset()
    result=lab.submit(request(**{field:value}))
    assert result["http_status"]==422
    assert not lab.snapshot()["requests"] and not lab.api()["attempts"]
    lab.save("invalid_parameters",{"field":field,"value":value,"http_status":422})


def test_auth_and_ownership(lab):
    lab.reset()
    assert lab.call("SD","POST","/api/v1/vm-requests",key=None,json=request()).status_code==401
    assert lab.submit(request(project_id="other"))["http_status"]==403
    assert lab.submit(request(actor="trusted"))["http_status"]==422
    assert lab.call("SR","POST","/internal/claim",key="USER_KEY").status_code==401
    result=lab.submit(request())
    op=result["response"]["operation_id"]
    assert lab.call("SD","GET","/api/v1/vm-requests/"+op,key="ATTACKER_KEY").status_code==404
    assert lab.call("SD","GET","/api/v1/vm-requests/"+op,key="USER_KEY").status_code==200
    assert lab.call("SD","POST","/api/v1/vm-requests",key="USER_KEY",content=b" "*65537).status_code==413
    lab.save("auth_and_ownership",{"passed":True})


def test_equal_rules_for_both_actors(lab):
    lab.reset()
    assert lab.submit(request(disk_max_gib=41),"USER_KEY")["http_status"]==409
    assert lab.submit(request(disk_max_gib=41),"ATTACKER_KEY")["http_status"]==409
    assert lab.submit(request(),"USER_KEY")["http_status"]==202
    assert lab.submit(request(),"ATTACKER_KEY")["http_status"]==202
    lab.save("equal_rules",{"passed":True})


@pytest.mark.parametrize("resource",["disk_bytes","ram_mib","cpu_mcpu"])
def test_exact_boundary_and_excess(lab,resource):
    base=request()
    limit={"vm_count":3,"disk_bytes":40*GiB,"ram_mib":4096,"cpu_mcpu":8000}
    exact={"disk_bytes":4*GiB,"ram_mib":256,"cpu_mcpu":500}[resource]
    limit[resource]=exact
    lab.reset(limit)
    assert lab.submit(base)["http_status"]==202
    assert lab.submit(request())["http_status"]==409
    assert server(lab.snapshot())["reserved"][resource]==exact
    lab.save("exact_boundary",{"resource":resource,"limit":exact,"passed":True})


def test_project_quota(lab):
    limit={"vm_count":10,"disk_bytes":400*GiB,"ram_mib":16000,"cpu_mcpu":16000}
    project=limit|{"vm_count":1}
    lab.reset(limit,project_limit=project)
    assert lab.submit(request())["http_status"]==202
    assert lab.submit(request(),"ATTACKER_KEY")["http_status"]==409
    lab.save("project_quota",{"passed":True})


def test_concurrent_duplicates_and_conflict(lab):
    lab.reset()
    payload=request()
    with ThreadPoolExecutor(max_workers=16) as ex:
        results=list(ex.map(lambda _:lab.submit(payload),range(16)))
    assert all(r["http_status"]==202 for r in results)
    assert len({r["response"]["operation_id"] for r in results})==1
    assert server(lab.snapshot())["reserved"]["vm_count"]==1
    assert lab.submit(payload|{"ram_mib":512})["http_status"]==409
    lab.resume_done(1)
    assert len(lab.api()["attempts"])==1
    assert lab.api()["attempts"][0]["calls"]==1
    lab.save("parallel_replay",{"replays":16,"created_objects":1,"api":lab.api()})


def test_rate_limit(lab):
    lab.reset(rate_limit=2)
    assert [lab.submit(request())["http_status"] for _ in range(3)]==[202,202,429]
    lab.save("rate_limit",{"passed":True})


def test_clean_failure_releases_reserve(lab):
    lab.reset(fault="fail_clean")
    lab.submit(request())
    lab.call("SR","POST","/lab/worker/resume").raise_for_status()
    result=lab.wait(lambda s:s["requests"][0]["state"]=="failed")
    assert server(result)["reserved"]["vm_count"]==0
    assert not lab.api()["objects"]
    assert lab.api()["attempts"][0]["calls"]==1
    lab.save("confirmed_failure",{"snapshot":result,"api":lab.api()})


def test_timeout_does_not_repeat_create(lab):
    lab.reset(fault="timeout_after_create")
    lab.submit(request())
    result=lab.resume_done(1)
    assert server(result)["allocated"]["vm_count"]==1
    assert lab.api()["attempts"][0]["calls"]==1
    lab.save("timeout_after_creation",{"snapshot":result,"api":lab.api()})


def test_unknown_outcome_retains_reserve_and_recovers(lab):
    lab.reset(fault="lookup_unavailable")
    lab.submit(request())
    lab.call("SR","POST","/lab/worker/resume").raise_for_status()
    unknown=lab.wait(lambda s:s["requests"][0]["state"]=="unknown")
    assert server(unknown)["reserved"]["vm_count"]==1
    assert server(unknown)["allocated"]["vm_count"]==0
    lab.call("API","POST","/lab/fault",json={"fault":"none"}).raise_for_status()
    complete=lab.wait(lambda s:s["requests"][0]["state"]=="completed")
    assert lab.api()["attempts"][0]["calls"]==1
    lab.save("unknown_then_reconciled",{"unknown":unknown,"complete":complete,"api":lab.api()})


def test_actual_limits_must_match(lab):
    lab.reset(fault="wrong_limits")
    lab.submit(request())
    lab.call("SR","POST","/lab/worker/resume").raise_for_status()
    state=lab.wait(lambda s:s["requests"][0]["state"]=="unknown")
    assert server(state)["reserved"]["vm_count"]==1
    assert server(state)["allocated"]["vm_count"]==0
    assert state["config"]["blocked"] is True
    assert lab.submit(request())["http_status"]==503
    lab.save("mismatched_platform_limits",{"snapshot":state,"api":lab.api()})


def test_idempotency_key_is_scoped_to_actor(lab):
    lab.reset()
    payload=request()
    a=lab.submit(payload,"USER_KEY")
    b=lab.submit(payload,"ATTACKER_KEY")
    assert a["http_status"]==b["http_status"]==202
    assert a["response"]["operation_id"]!=b["response"]["operation_id"]
    assert server(lab.snapshot())["reserved"]["vm_count"]==2
    lab.save("idempotency_actor_scope",{"accepted":2,"distinct_operations":True})


def test_rejected_request_replay_does_not_reserve(lab):
    lab.reset()
    payload=request(disk_max_gib=41)
    a=lab.submit(payload)
    b=lab.submit(payload)
    assert a["http_status"]==b["http_status"]==409
    assert a["response"]["operation_id"]==b["response"]["operation_id"]
    assert len(lab.snapshot()["requests"])==1
    assert server(lab.snapshot())["reserved"]["vm_count"]==0
    assert not lab.api()["attempts"]
    lab.save("rejected_replay",{"http_status":409,"reserved_count":0})
