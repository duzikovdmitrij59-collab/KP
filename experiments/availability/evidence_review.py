"""Interval-counter review; original measurements and legacy quality flags stay intact."""
import copy
import hashlib
import io
import json
import math
from pathlib import Path
import zipfile

from analyze_pair import read_measurement

POLICY = 'interval-counters-v1'
MEMORY = 192 * 1024**2


def interval_evidence(samples, start, end):
    result = {'policy': POLICY, 'interval_evidence_valid': False,
              'scope': 'Mean guest CPU between cumulative counters; memory at sample times. Network delivery intervals are reported separately.'}
    if not (math.isfinite(start) and math.isfinite(end) and end > start):
        result['reason'] = 'invalid_window'; return result
    rows = sorted(samples, key=lambda x:x['monotonic'])
    left = [x for x in rows if x['monotonic'] <= start]
    right = [x for x in rows if x['monotonic'] >= end]
    if not left or not right:
        result['reason'] = 'missing_window_boundary'; return result
    selected = left[-1:] + [x for x in rows if start < x['monotonic'] < end] + right[:1]
    result['sample_count'] = len(selected)
    if len(selected) < 5:
        result['reason'] = 'fewer_than_five_samples'; return result
    intervals = []
    for a,b in zip(selected,selected[1:]):
        fields = ('cpu_total','cpu_idle','memory_file_bytes')
        if any(type(x.get(k)) is not int for x in (a,b) for k in fields):
            result['reason']='invalid_counter_type'; return result
        total=b['cpu_total']-a['cpu_total']; idle=b['cpu_idle']-a['cpu_idle']
        gap=b['monotonic']-a['monotonic']
        if gap<=0 or total<=0 or idle<0 or idle>total:
            result['reason']='counter_reset_or_invalid_interval'; return result
        if a['memory_file_bytes']!=MEMORY or b['memory_file_bytes']!=MEMORY:
            result['reason']='memory_sample_mismatch'; return result
        intervals.append({'left_monotonic':a['monotonic'],'right_monotonic':b['monotonic'],
                          'delivery_gap_seconds':gap,'cpu_total_delta':total,'cpu_idle_delta':idle,
                          'mean_cpu_percent':100*(total-idle)/total})
    result.update(intervals=intervals, max_delivery_gap_seconds=max(x['delivery_gap_seconds'] for x in intervals),
                  min_interval_mean_cpu_percent=min(x['mean_cpu_percent'] for x in intervals),
                  memory_file_bytes=MEMORY,
                  legacy_delivery_limit_exceeded=any(x['delivery_gap_seconds']>12 for x in intervals))
    result['interval_evidence_valid']=all(x['mean_cpu_percent']>=70 for x in intervals)
    result['reason']='interval_cpu_and_memory_confirmed' if result['interval_evidence_valid'] else 'interval_cpu_below_70_percent'
    return result


def phase_evidence_ok(phase):
    if phase.get('load_policy')==POLICY:
        values=phase.get('interval_load_evidence',[])
        return bool(phase.get('observation_confirmed') and phase.get('interval_load_valid') and values and
                    all(x.get('interval_evidence_valid') for x in values))
    return bool(phase.get('load_valid'))


def review_previous(path, destination=None, expected_sha256=None):
    raw=Path(path).read_bytes()
    digest=hashlib.sha256(raw).hexdigest()
    if expected_sha256 and digest!=expected_sha256:raise ValueError('Recovery source SHA-256 mismatch')
    if len(raw)>16*1024**2:raise ValueError('Recovery archive is too large')
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if sum(x.file_size for x in z.infolist())>30*1024**2:raise ValueError('Recovery contents are too large')
        names=z.namelist()
        if len(set(names))!=len(names) or any(Path(n).name!=n or '\\' in n for n in names):
            raise ValueError('Unexpected recovery archive member')
        report=json.loads(z.read('experiment.json'))
        if len(report.get('phases',[]))!=1 or not report.get('cleanup_complete'):
            raise ValueError('Recovery requires one cleaned-up baseline phase')
        phase=copy.deepcopy(report['phases'][0])
        if phase.get('condition')!='without_pattern' or not phase.get('observation_confirmed'):
            raise ValueError('Baseline observation was not confirmed')
        expected={'requests_each':5,'vscode_probes_each':12,'period_ms':5000,'deadline_ms':2000,'guest_memory_bytes':MEMORY}
        if any(report.get('fixed_plan',{}).get(k)!=v for k,v in expected.items()):
            raise ValueError('Baseline plan differs from the continued experiment')
        if Path(phase['archive']).name!=phase['archive']:raise ValueError('Invalid baseline archive path')
        windows=z.read(phase['archive']);measurement=read_measurement(windows,'without_pattern',phase['id'])
        proof=json.loads(z.read(phase['id']+'_observed.json'))['observation']
        if any(measurement['observation'][k]!=proof.get(k) for k in ('ready_sha256','done_sha256')):
            raise ValueError('Baseline archive does not match the observed receipt')
        requests=report.get('baseline_requests',[])
        if len(requests)!=5 or any(r.get('http_status')!=202 for r in requests):
            raise ValueError('Five baseline creation requests were not confirmed')
        expected_resource={'vm_count':1,'disk_bytes':4*1024**3,'ram_mib':512,'cpu_mcpu':1000}
        if any(r['message']['resource']!=expected_resource for r in requests):raise ValueError('Baseline VM resources changed')
        operations=[r['message']['operation_id'] for r in requests]
        if len(set(operations))!=5:raise ValueError('Duplicate baseline operations')
        metrics=[json.loads(line) for line in z.read('guest_metrics.jsonl').splitlines() if line.strip()]
        start=phase['load_window_start_monotonic'];end=phase['load_window_end_monotonic']
        values=[{'operation_id':op,**interval_evidence([x for x in metrics if x['operation_id']==op],start,end)} for op in operations]
        if not all(x['interval_evidence_valid'] for x in values):raise ValueError('Interval evidence does not support recovery')
        inventory=json.loads(z.read('without_pattern_vms.json'))
        records={x['operation_id']:x for x in inventory['records']}
        for op in operations:
            r=records.get(op,{})
            actual=r.get('actual',{})
            if (r.get('state')!='running' or r.get('resource')!=expected_resource or
                actual.get('memory_mib')!=512 or actual.get('cpus')!=1 or actual.get('disk_mib')!=4096):
                raise ValueError('Baseline UTM configuration was not confirmed')
        phase.update(load_policy=POLICY,interval_load_evidence=values,interval_load_valid=True,
                     recovered=True,host_metrics_file='baseline_host_metrics.jsonl',
                     source_experiment_id=report['id'],source_archive_sha256=digest)
        phase['vscode']={k:v for k,v in measurement.items() if k not in ('rows','system','observation')}
        recovery={'source_experiment_id':report['id'],'source_archive_sha256':digest,
                  'original_load_valid':report['phases'][0]['load_valid'],'original_error':report.get('error'),
                  'review_policy':POLICY,'review_was_after_baseline':True,'separate_runs':True,
                  'note':'Original 12-second delivery-gap check failed. The baseline is retained verbatim; CPU is reviewed as interval means from cumulative counters. This is an exploratory comparison of separate runs, with unmeasured changes in background load.'}
        if destination is not None:
            dest=Path(destination);dest.mkdir(exist_ok=True,parents=True)
            (dest/'baseline_source.zip').write_bytes(raw)
            (dest/phase['archive']).write_bytes(windows)
            (dest/'baseline_host_metrics.jsonl').write_bytes(z.read('host_metrics.jsonl'))
            (dest/'baseline_review.json').write_text(json.dumps({'recovery':recovery,'phase':phase},ensure_ascii=False,indent=2)+'\n')
        return {'phase':phase,'recovery':recovery,
                'host':{k:report[k] for k in ('mac_model','host_ram_bytes','host_cpus')},
                'initial_inventory':report['initial_inventory']}


def check_recovery_host(previous, report):
    for key,value in previous['host'].items():
        if str(report.get(key))!=str(value):raise ValueError('Mac configuration changed: '+key)
    before={x['id']:(x['name'],x['status']) for x in previous['initial_inventory']}
    after={x['id']:(x['name'],x['status']) for x in report['initial_inventory']}
    if before!=after:raise ValueError('Original VM inventory changed since the baseline')
