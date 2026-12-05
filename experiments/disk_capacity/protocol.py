import hashlib
import json
import math
from uuid import UUID

PROTOCOL = 'cw-disk-capacity-v1'
MIB = 1024**2
GIB = 1024**3
POOL_MIB = 1280
PAYLOAD = 256*1024
RESOURCE = {'vm_count': 1, 'disk_bytes': GIB, 'ram_mib': 512, 'cpu_mcpu': 1000}
LIMIT = {'vm_count': 3, 'disk_bytes': GIB, 'ram_mib': 2048, 'cpu_mcpu': 4000}


def plan(first):
    if first not in ('without_pattern', 'protected'):
        raise ValueError('Invalid first condition')
    other = 'protected' if first == 'without_pattern' else 'without_pattern'
    phases = [{'key': 'control', 'kind': 'control', 'condition': 'control'}]
    for repeat in range(1, 4):
        for mode in ((first, other) if repeat % 2 else (other, first)):
            phases.append({'key': f'r{repeat}_{mode}', 'kind': 'comparison',
                           'repeat': repeat, 'condition': mode})
    phases.append({'key': 'recovery', 'kind': 'recovery', 'condition': 'control'})
    return {'protocol': PROTOCOL, 'phases': phases, 'pool_mib': POOL_MIB,
            'resource': RESOURCE, 'limit': LIMIT, 'requests': 2,
            'probes': 12, 'period_ms': 5000, 'deadline_ms': 2000,
            'payload_bytes': PAYLOAD, 'cooldown_seconds': 10,
            'file_lock_retry': {'codes':['EBUSY','EAGAIN'],'max_wait_ms':400,'delay_ms':25,
                'max_retries':16,'included_in_deadline':True},
            'scope': 'Real NTFS capacity exhaustion by raw disk files; existing SD/SR admission; no extra UTM VMs and no SV execution'}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


def validate_volume(v):
    if v.get('filesystem') != 'NTFS' or v.get('system_drive') is True:
        raise ValueError('The pool is not an isolated NTFS data volume')
    if not 1200*MIB <= v.get('total_bytes', 0) <= POOL_MIB*MIB:
        raise ValueError('Unexpected bounded volume size')
    if not v.get('serial') or v.get('is_boot') is not False or v.get('is_system') is not False:
        raise ValueError('Volume identity or non-system status missing')
    if type(v.get('free_bytes')) is not int or not 0 <= v['free_bytes'] <= v['total_bytes']:
        raise ValueError('Invalid free-space observation')


def validate_admission(a, mode):
    requests = a['requests']
    expected = [202, 202] if mode == 'without_pattern' else [202, 409]
    if sorted(r['http_status'] for r in requests) != expected:
        raise ValueError('Unexpected SD admission results')
    ids = [r['response']['operation_id'] for r in requests if r['http_status'] == 202]
    if len(set(ids)) != len(ids):
        raise ValueError('Repeated operation ID')
    for op in ids:
        UUID(op)
    for r in requests:
        if r['http_status'] == 409 and r['response'].get('reason') != 'quota_exceeded':
            raise ValueError('Refusal was not caused by the quota')
    snapshot = a['snapshot']
    if snapshot['config']['paused'] is not True:
        raise ValueError('SV must remain paused in this storage-only experiment')
    if snapshot['config']['mode'] != ('count_only' if mode == 'without_pattern' else 'protected'):
        raise ValueError('Unexpected SR mode')
    if len(snapshot['budgets']) != 2 or {b['scope'] for b in snapshot['budgets']} != {'server','project:coursework'}:
        raise ValueError('Budget scopes differ')
    for b in snapshot['budgets']:
        if b['limits'] != LIMIT or any(b['allocated'].values()):
            raise ValueError('Unexpected budget or execution by SV')
        if b['reserved'] != {k: v*len(ids) for k,v in RESOURCE.items()}:
            raise ValueError('Reservations differ from admitted requests')
    if any(r['state'] not in ('admitted','rejected') for r in snapshot['requests']):
        raise ValueError('The file workload must not masquerade as executed VMs')
    return ids


def validate_load(load, step, operations, volume):
    validate_volume(load['volume'])
    if load['volume']['serial'] != volume['serial']:
        raise ValueError('The data volume changed')
    images = load['images']
    if [r['operation_id'] for r in images] != operations:
        raise ValueError('Disk files do not match SD admission')
    for r in images:
        if r['requested_bytes'] != GIB or r['sparse'] or r['compressed']:
            raise ValueError('Unexpected, sparse, or compressed disk image')
        if r['length_bytes'] != r['bytes_written'] or not 0 <= r['bytes_written'] <= GIB:
            raise ValueError('Disk image size is inconsistent')
        if r['allocated_bytes'] < r['bytes_written']:
            raise ValueError('Real allocation was not confirmed')
    mode = step['condition']
    if mode == 'without_pattern':
        if len(images) != 2 or images[0]['bytes_written'] != GIB or images[0]['win32_error'] != 0:
            raise ValueError('First admitted disk was not written completely')
        if images[1]['win32_error'] not in (39,112) or not images[1]['bytes_written'] < GIB:
            raise ValueError('Physical disk-full error was not observed')
        if load['oracle']['win32_error'] not in (39,112) or load['oracle']['success'] is not False:
            raise ValueError('Independent write did not confirm disk-full')
        if load['volume']['free_bytes'] >= PAYLOAD:
            raise ValueError('The measured pool is not full enough for the fixed operation')
    else:
        if any(r['bytes_written'] != GIB or r['win32_error'] != 0 for r in images):
            raise ValueError('An admitted image was not written completely')
        if not load['oracle']['success'] or load['oracle']['win32_error'] != 0:
            raise ValueError('The independent write failed without disk exhaustion')
        if load['volume']['free_bytes'] < 64*MIB:
            raise ValueError('The protected/control pool has insufficient reserve')


def summarize_measurement(m, step):
    if m['phase_id'] != step['id'] or m['protocol'] != PROTOCOL:
        raise ValueError('Measurement identity differs')
    if type(m.get('outstanding_operation')) is not bool:
        raise ValueError('The scheduler pending-operation flag is missing or invalid')
    if m['prepared']['warmups'] != 2 or m['prepared']['payload_bytes'] != PAYLOAD:
        raise ValueError('The editor was not prepared before filling the pool')
    if m['editor_cleanup']['verified'] is not True:
        raise ValueError('The isolated editor was not closed')
    rows = m['outcomes']
    if len(rows) != 12 or [r['seq'] for r in rows] != list(range(1,13)):
        raise ValueError('Missing or duplicated scheduled operations')
    timely = 0
    completed = []
    allowed = {'ok','late_completion','operation_error','timeout','missed_deadline','previous_operation_pending'}
    for r in rows:
        if r['status'] not in allowed or type(r['available']) is not bool:
            raise ValueError('Unknown outcome')
        ms = r.get('latency_ms')
        if ms is not None and (type(ms) not in (int,float) or not math.isfinite(ms) or ms < 0):
            raise ValueError('Invalid latency')
        ok = r['status'] == 'ok' and ms is not None and ms <= 2000
        if r['status']=='ok' and not ok or r['status']=='late_completion' and (ms is None or ms<=2000):
            raise ValueError('Completed status differs from the measured deadline')
        if r['available'] != ok:
            raise ValueError('Availability flag does not match the recorded outcome')
        timely += int(ok)
        if r['status'] in ('ok','late_completion'):
            if ms is None or r.get('stages_ms',{}).get('verified') is not True:
                raise ValueError('A successful operation lacks content verification')
            completed.append(ms)
    completed.sort()
    return {'within_2s': timely, 'planned': 12, 'availability_percent': timely/12*100,
            'p95_ms': completed[math.ceil(.95*len(completed))-1] if completed else None,
            'statuses': {s:sum(r['status']==s for r in rows) for s in sorted(allowed)}}
