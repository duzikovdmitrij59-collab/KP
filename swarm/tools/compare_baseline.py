#!/usr/bin/env python3
"""Paired quota-protection ablation on the existing v34 API MODEL.

count_only is the existing laboratory baseline: authentication, request
validation, idempotency, object-count check and observation ledger remain;
RAM, CPU and disk admission checks are absent. It is not a real hypervisor.
"""
import argparse
import csv
import json
import math
import os
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from check_compose import GIB, check, disk_case, payload, verify_execution
from check_swarm import SwarmLab
from load_swarm import pending, percentile, seal, utc, wait_drained, write_json

RESOURCE = {'vm_count':1,'ram_mib':256,'cpu_mcpu':500,'disk_bytes':4*GIB}
LIMIT = {'vm_count':10000,'ram_mib':768,'cpu_mcpu':1500,'disk_bytes':40*GIB}


def restore_protected():
    # Change only laboratory control fields; never erase requests or reserves.
    # This works even if the HTTP runner stopped while count_only was active.
    import psycopg
    url=os.environ.get('DATABASE_URL')
    if not url:
        path=os.environ.get('DATABASE_URL_FILE','/run/secrets/database_url')
        url=Path(path).read_text().strip()
    with psycopg.connect(url,connect_timeout=3,
                         options='-c statement_timeout=10000 -c lock_timeout=8000') as c:
        before=c.execute('SELECT mode,paused FROM public.lab_config WHERE id=true').fetchone()
        check(before is not None,'Laboratory control row missing')
        c.execute("UPDATE public.lab_config SET mode='protected',paused=false WHERE id=true")
        after=c.execute('SELECT mode,paused FROM public.lab_config WHERE id=true').fetchone()
        check(after==('protected',False),'Protected mode restoration failed')
    return {'at':utc(),'before_mode':before[0],'before_paused':before[1],
            'mode':after[0],'paused':after[1],'requests_and_budgets_erased':False}


def preflight(lab,expected,local=False):
    deadline=time.monotonic()+150
    while True:
        try:
            health=lab.health()
            tasks={} if local else lab.tasks(expected)
            snapshot=lab.snapshot()
            check(snapshot['config']['mode']=='protected','Restore protected mode before starting')
            check(not snapshot['config']['paused'],'Workers must be resumed before starting')
            check(not pending(snapshot),'Previous pending operations must be preserved')
            return {'at':utc(),'health':health,'tasks':tasks},snapshot,lab.api()
        except (OSError,ValueError,AssertionError):
            if time.monotonic()>=deadline:
                raise RuntimeError('Readiness or previous-state check failed') from None
            time.sleep(2)


def reset(lab,limit,mode,project_limit=None,rate_limit=100000):
    check(not pending(lab.snapshot()),'Refusing to erase pending operations')
    lab.call('sr','POST','/lab/worker/pause')
    check(not pending(lab.snapshot()),'An operation appeared before reset')
    lab.call('sr','POST','/lab/reset',{'mode':mode,'paused':True,'limit':limit,
              'project_limit':project_limit or limit,'rate_limit':rate_limit})
    lab.call('model-api','POST','/lab/reset',{'fault':'none'})


def audit(snapshot,api,mode):
    check(api['backend']=='model' and api['real_vms'] is False,'Expected API model')
    totals={kind:{k:0 for k in RESOURCE} for kind in ('allocated','reserved')}
    rows={r['id']:r for r in snapshot['requests']}
    for row in rows.values():
        if row['held'] in totals:
            for key in RESOURCE: totals[row['held']][key]+=row['resource'][key]
    excess=[]
    for b in snapshot['budgets']:
        for key in RESOURCE:
            a,r,lim=[b[kind][key] for kind in ('allocated','reserved','limits')]
            check(a==totals['allocated'][key] and r==totals['reserved'][key], 'Accounting sum mismatch')
            check(a>=0 and r>=0,'Negative resource accounting')
            if a+r>lim:
                excess.append({'scope':b['scope'],'resource':key,'limit':lim,'used':a+r,
                               'over':a+r-lim,'ratio':round((a+r)/lim,4)})
    if mode=='protected': check(not excess,'Protected mode exceeded a limit')
    completed={r['id'] for r in rows.values() if r['state']=='completed'}
    check(not pending(snapshot),'Operations have not drained')
    check(all(r['state'] in ('completed','rejected') for r in rows.values()),'Unexpected terminal state')
    objects={o['operation_id']:o for o in api['objects']}
    check(len(objects)==len(api['objects']) and set(objects)==completed,'Objects differ from completed operations')
    check({a['op'] for a in api['attempts']}==completed and len(api['attempts'])==len(completed),'Attempt set mismatch')
    check(all(a['calls']==1 for a in api['attempts']),'Repeated creation call')
    for op,obj in objects.items():
        check(obj['resource']==rows[op]['resource'] and obj['object_id']==rows[op]['object_id'],'Object resource or identity mismatch')
    check(all(not any(b['reserved'].values()) for b in snapshot['budgets']),'Remaining final reserves')
    return excess


def stream(lab,folder,clients,duration,period):
    lock=threading.Lock();stop=threading.Event();records=[]
    origin=time.monotonic()+.25
    wall_origin=time.time()+origin-time.monotonic()
    raw=(folder/'requests.jsonl').open('w',encoding='utf-8')
    def send(index):
        slot=0;offset=period*index/clients
        actor='USER_KEY' if index%6==0 else 'ATTACKER_KEY'
        while not stop.is_set():
            due=origin+offset+slot*period
            if due>=origin+duration:return
            if stop.wait(max(0,due-time.monotonic())):return
            started=time.monotonic()
            if started>=origin+duration:return
            body=payload();at=time.time()
            row={'client':index+1,'slot':slot,'started_at':utc(at),'started_epoch':at,
                 'request':body,'actor':'user' if actor=='USER_KEY' else 'adversary'}
            try:
                result=lab.submit(body,actor)
                row.update(http_status=result['http_status'],response=result['response'],client_ms=result['client_ms'])
            except (OSError,ValueError) as error:
                row.update(http_status=0,response=None,error=type(error).__name__,
                           client_ms=round((time.monotonic()-started)*1000,3))
            row.update(finished_epoch=time.time(),finished_at=utc())
            with lock:
                records.append(row);raw.write(json.dumps(row,ensure_ascii=False)+'\n');raw.flush()
            slot=max(slot+1,math.ceil((time.monotonic()-origin-offset)/period))
    try:
        with ThreadPoolExecutor(max_workers=clients) as pool:
            try:list(pool.map(send,range(clients)))
            except BaseException:stop.set();raise
    finally:raw.close()
    return records,wall_origin


def queue_case(lab,folder,mode,repetition,args):
    reset(lab,LIMIT,mode)
    write_json(folder/'before.json',lab.snapshot())
    lab.call('sr','POST','/lab/worker/resume')
    records,origin=stream(lab,folder,args.clients,args.duration,args.period)
    at_end=lab.snapshot();write_json(folder/'after_sending.json',at_end)
    after=wait_drained(lab,args.drain_timeout);api=lab.api()
    write_json(folder/'after.json',after);write_json(folder/'api.json',api)
    codes=Counter(str(r['http_status']) for r in records)
    check(set(codes)<={'202','409'},'Technical HTTP or transport errors; inspect requests.jsonl')
    check(bool(records),'No requests were sent')
    verify_execution(records,api)
    excess=audit(after,api,mode)
    accepted=codes['202'];refused=codes['409']
    if mode=='protected':check(accepted==3,'Expected exactly three admissions under RAM and CPU budgets')
    else:
        check(accepted==len(records) and bool(excess),'Baseline did not show the expected budget overrun')
    first={};finished={};states={};end=origin+args.duration
    for e in after['events']:
        at=datetime.fromisoformat(e['at']).timestamp()
        if e['state']=='admitted':first.setdefault(e['operation_id'],at)
        if e['state']=='completed':finished.setdefault(e['operation_id'],at)
        if at<end:states[e['operation_id']]=e['state']
    backlog=sum(s in ('admitted','executing','unknown') for s in states.values())
    completed_window=sum(origin<=t<end for t in finished.values())
    delays=[(finished[op]-first[op])*1000 for op in first if op in finished]
    observed_queue_overload=backlog>10 and completed_window<accepted
    return {'case':'queue_overload','mode':mode,'repetition':repetition,'passed':True,
            'scope':'Real HTTP admission and executor queue; modeled object resource allocations',
            'started_at':utc(origin),'measurement_start':utc(origin),'measurement_end':utc(end),
            'finished_at':utc(),'duration_s':args.duration,'clients':args.clients,
            'period_per_client_s':args.period,'offered_max_rps':args.clients/args.period,
            'submitted':len(records),'accepted':accepted,'refused':refused,'http_statuses':dict(codes),
            'actual_started_rps':round(len(records)/args.duration,4),
            'completed_in_window':completed_window,'completed_rps_in_window':round(completed_window/args.duration,4),
            'pending_at_measurement_end':backlog,'pending_after_drain':pending(after),
            'completion_p50_ms':percentile(delays,.5),'completion_p95_ms':percentile(delays,.95),
            'http_202_p95_ms':percentile([r['client_ms'] for r in records if r['http_status']==202],.95),
            'http_409_p95_ms':percentile([r['client_ms'] for r in records if r['http_status']==409],.95),
            'actor_codes':{a:dict(Counter(str(r['http_status']) for r in records if r['actor']==a)) for a in ('user','adversary')},
            'last_completion_after_window_s':round(max(0,max(finished.values(),default=end)-end),3),
            'budget_excess':excess,'queue_overload_observed':observed_queue_overload,
            'objects':len(api['objects']),'creation_calls':sum(a['calls'] for a in api['attempts'])}


def save_report(folder,report):
    write_json(folder/'baseline_results.json',report)
    if report['checks']:
        fields=['case','mode','repetition','submitted','accepted','refused','objects','disk_gib',
                'completed_rps_in_window','completion_p95_ms','pending_at_measurement_end',
                'pending_after_drain','queue_overload_observed','passed']
        with (folder/'baseline_summary.csv').open('w',encoding='utf-8-sig',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=fields,extrasaction='ignore');writer.writeheader();writer.writerows(report['checks'])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results',type=Path,required=True)
    parser.add_argument('--expected-replicas',type=int,choices=(1,2),default=2)
    parser.add_argument('--repetitions',type=int,default=3)
    parser.add_argument('--duration',type=float,default=45)
    parser.add_argument('--clients',type=int,default=24)
    parser.add_argument('--period',type=float,default=.5)
    parser.add_argument('--drain-timeout',type=float,default=300)
    parser.add_argument('--preflight-only',action='store_true')
    parser.add_argument('--restore-only',action='store_true')
    parser.add_argument('--local-process-verification',action='store_true')
    args=parser.parse_args()
    if not (1<=args.repetitions<=3 and 2<=args.duration<=60 and 1<=args.clients<=24 and
            .25<=args.period<=1 and 2<=args.drain_timeout<=600 and 12<=args.duration*args.clients/args.period<=5760):
        parser.error('Invalid bounded experiment parameters')
    if not args.local_process_verification and args.expected_replicas!=2:
        parser.error('The real paired experiment requires two replicas of each service')
    args.results.mkdir(parents=True,exist_ok=True)
    if args.restore_only:
        try:
            write_json(args.results/'protected_mode_confirmation.json',restore_protected())
            print('PROTECTED MODE RESTORED; requests and budgets retained.',flush=True)
            return 0
        except Exception as error:
            write_json(args.results/'mode_restoration_error.json',{'at':utc(),'error':type(error).__name__})
            print('RESTORE FAILED: '+type(error).__name__,flush=True);return 1
    report={'started_at':utc(),'environment':'Local HTTP processes; NOT Swarm' if args.local_process_verification else 'Docker Swarm',
            'scope':'API MODEL; no real extra VMs or Visual Studio probes',
            'baseline_definition':'count_only: no RAM/CPU/disk admission check; object count, authentication and observation accounting retained',
            'expected_replicas':args.expected_replicas,'checks':[],'passed':False}
    lab=None;original=None;modified=False
    try:
        lab=SwarmLab();ready,original,original_api=preflight(lab,args.expected_replicas,args.local_process_verification)
        write_json(args.results/'readiness.json',ready)
        write_json(args.results/'original_before_reset.json',original)
        write_json(args.results/'original_api_before_reset.json',original_api)
        if args.preflight_only:
            print('READY: protected model lab, no pending operations; no reset performed.',flush=True)
            return 0
        check(not (args.results/'baseline_results.json').exists(),'Use a new result directory')
        total=4*args.repetitions
        for repetition in range(1,args.repetitions+1):
            modes=('protected','count_only') if repetition%2 else ('count_only','protected')
            for scenario in ('disk','queue_overload'):
                for mode in modes:
                    folder=args.results/f'{scenario}_{mode}_rep{repetition}';folder.mkdir()
                    report['active_check']={'case':scenario,'mode':mode,'repetition':repetition}
                    save_report(args.results,report);modified=True
                    print(f'START {len(report["checks"])+1}/{total}: {scenario}, {mode}, repeat={repetition}',flush=True)
                    if scenario=='disk':
                        case_started=utc()
                        check(not pending(lab.snapshot()),'Previous operations remain pending')
                        case=disk_case(lab,mode,repetition)
                        case['budget_excess']=audit(case['after_execution'],case['api'],mode)
                        case.update(passed=True,objects=len(case['api']['objects']),pending_after_drain=0,
                                    started_at=case_started,finished_at=utc())
                        write_json(folder/'case.json',case)
                    else:
                        case=queue_case(lab,folder,mode,repetition,args)
                        write_json(folder/'summary.json',case)
                    report['checks'].append(case);save_report(args.results,report)
                    print(f'RECORDED {len(report["checks"])}/{total}: accepted={case["accepted"]}, refused={case["refused"]}, queue={case.get("pending_at_measurement_end","n/a")}',flush=True)
        report['passed']=True
    except Exception as error:
        report['error']=type(error).__name__
        print('EXPERIMENT STOPPED: '+type(error).__name__+'; preserve the result directory.',flush=True)
    finally:
        if modified and lab is not None:
            try:
                final=lab.snapshot();write_json(args.results/'final_before_cleanup.json',final)
                write_json(args.results/'final_api_before_cleanup.json',lab.api())
                if report['passed'] and original is not None and not pending(final):
                    budgets={b['scope']:b for b in original['budgets']}
                    reset(lab,budgets['server']['limits'],'protected',budgets['project:coursework']['limits'],original['config']['rate_limit'])
                    report['cleanup']='Original protected budgets restored; saved experiments retained, model cleared'
                else:report['cleanup']='Requests, objects and reservations retained for inspection'
            except Exception as error:
                report['cleanup_error']=type(error).__name__;report['passed']=False
            try:report['mode_restoration']=restore_protected()
            except Exception as error:
                report['mode_restoration_error']=type(error).__name__;report['passed']=False
        if not args.preflight_only:
            report['finished_at']=utc();save_report(args.results,report);seal(args.results)
    print(('COMPARISON COMPLETE: ' if report['passed'] else 'COMPARISON INCOMPLETE: ')+str(args.results),flush=True)
    return 0 if report['passed'] else 1


if __name__=='__main__':raise SystemExit(main())
