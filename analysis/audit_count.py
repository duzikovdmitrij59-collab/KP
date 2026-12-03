"""Independently verify the six paired C2 cases from the user's raw archive."""
import csv
import hashlib
import io
import json
from pathlib import Path
import tarfile

RESOURCE = ('vm_count', 'disk_bytes', 'ram_mib', 'cpu_mcpu')


def require(value, message):
    if not value:
        raise ValueError(message)


def audit_archive(archive, output):
    archive, output = Path(archive), Path(output)
    with tarfile.open(archive, 'r:gz') as tar:
        files = {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}
    candidates = [p for p in files if p.endswith('/count_scenario_results.json')]
    require(len(candidates) == 1, 'Expected exactly one completed count comparison')
    name = candidates[0]
    prefix = name.rsplit('/', 1)[0] + '/'
    report = json.loads(files[name])
    require(report['passed'] is True and len(report['checks']) == 6, 'Incomplete comparison')
    require(report['real_extra_vms'] is False and report['vscode_under_attack_measured'] is False,
            'Unexpected scope')
    rows = []
    all_operation_ids = set()
    for case in report['checks']:
        mode, rep = case['mode'], case['repetition']
        label = f'{mode} repetition {rep}'
        require(mode in ('protected', 'racy_count') and rep in (1, 2, 3), label)
        responses = case['responses']
        require(len(responses) == 24, label + ': request count')
        require({r['http_status'] for r in responses} <= {202, 409}, label + ': HTTP error')
        ops = {r['response']['operation_id']: r for r in responses}
        require(len(ops) == 24, label + ': distinct operations')
        require(not all_operation_ids.intersection(ops), label + ': operation reused across cases')
        all_operation_ids.update(ops)
        accepted = {k for k, v in ops.items() if v['http_status'] == 202}
        rejected = set(ops) - accepted
        require(len(accepted) == case['accepted'] and len(rejected) == case['refused'], label + ': summary')
        actors = {a: sum(r['actor'] == a for r in responses) for a in ('user', 'adversary')}
        require(actors == {'user': 4, 'adversary': 20}, label + ': actor workload')
        api = case['api']
        require(api['backend'] == 'model' and api['real_vms'] is False, label + ': backend')
        objects = {o['operation_id']: o for o in api['objects']}
        attempts = {a['op']: a for a in api['attempts']}
        require(len(objects) == len(api['objects']) and set(objects) == accepted, label + ': objects')
        require(len(attempts) == len(api['attempts']) and set(attempts) == accepted, label + ': attempts')
        require(all(a['calls'] == 1 and a['clean_failure'] == 0 for a in attempts.values()), label + ': repeated API call')
        resource_excess = {}
        for stage, snap in [('before', case['before_execution']), ('after', case['after_execution'])]:
            request_rows = {r['id']: r for r in snap['requests']}
            require(set(request_rows) == set(ops), label + ': ledger IDs')
            require(snap['config']['mode'] == mode, label + ': active mode')
            total = {kind: {k: 0 for k in RESOURCE} for kind in ('allocated', 'reserved')}
            for op, row in request_rows.items():
                submitted = ops[op]['request']
                expected_resource = dict(vm_count=1, disk_bytes=submitted['disk_max_gib'] * 1024**3,
                                         ram_mib=submitted['ram_mib'], cpu_mcpu=submitted['cpu_limit_mcpu'])
                require(row['resource'] == expected_resource and row['actor'] == ops[op]['actor'], label + ': resource/actor')
                if op in rejected:
                    require(row['state'] == 'rejected' and row['held'] == 'none', label + ': rejected state')
                else:
                    require(row['held'] == ('reserved' if stage == 'before' else 'allocated'), label + ': holding state')
                    require(row['state'] == ('admitted' if stage == 'before' else 'completed'), label + ': operation state')
                if row['held'] in total:
                    for resource in RESOURCE:
                        total[row['held']][resource] += row['resource'][resource]
            require({b['scope'] for b in snap['budgets']} == {'server', 'project:coursework'}, label + ': scopes')
            for budget in snap['budgets']:
                for kind in total:
                    require(budget[kind] == total[kind], label + ': independently summed ledger resources')
                for resource in RESOURCE:
                    used = budget['allocated'][resource] + budget['reserved'][resource]
                    limit = budget['limits'][resource]
                    require(used >= 0 and limit > 0, label + ': negative value')
                    if mode == 'protected':
                        require(used <= limit, label + ': protected overcommit')
                    if stage == 'after' and budget['scope'] == 'server':
                        resource_excess[resource] = max(0, used - limit)
            if stage == 'after':
                require(all(v == 0 for v in total['reserved'].values()), label + ': leaked reserve')
                for op, obj in objects.items():
                    require(obj['running'] is True and obj['backend'] == 'model', label + ': object state')
                    require(obj['resource'] == request_rows[op]['resource'] and obj['object_id'] == request_rows[op]['object_id'], label + ': object identity/config')
        budget = next(b for b in case['after_execution']['budgets'] if b['scope'] == 'server')
        rows.append(dict(mode=mode, repetition=rep, submitted=24, accepted=len(accepted),
                         refused=len(rejected), objects=len(objects), limit_vm_count=budget['limits']['vm_count'],
                         allocated_vm_count=budget['allocated']['vm_count'], allocated_ram_mib=budget['allocated']['ram_mib'],
                         allocated_cpu_mcpu=budget['allocated']['cpu_mcpu'], allocated_disk_gib=budget['allocated']['disk_bytes']/1024**3,
                         count_excess=resource_excess['vm_count'], accepted_user=sum(ops[k]['actor']=='user' for k in accepted),
                         accepted_adversary=sum(ops[k]['actor']=='adversary' for k in accepted),
                         duration_s=case['duration_s'], independently_verified=True))
    require({(r['mode'], r['repetition']) for r in rows} == {(m, n) for m in ('racy_count','protected') for n in (1,2,3)}, 'Paired matrix incomplete')
    csv_rows = list(csv.DictReader(io.StringIO(files[prefix+'count_scenario_summary.csv'].decode('utf-8-sig'))))
    require(len(csv_rows) == 6, 'CSV row count')
    for source, checked in zip(csv_rows, rows):
        for key in ('submitted','accepted','refused','objects','count_excess'):
            require(int(source[key]) == checked[key], 'CSV disagrees with detailed report')
    guard = {phase: files[prefix+'baseline_guard_'+phase+'.txt'].decode().strip() for phase in ('before','during','after')}
    require(guard == {'before':'false','during':'true','after':'false'}, 'Unsafe flag not restored')
    restoration = json.loads(files[prefix+'count_mode_restoration.json'])
    require(restoration['mode']=='protected' and restoration['paused'] is False and restoration['requests_and_budgets_erased'] is False,
            'Control restoration not confirmed')
    require(report['mode_restoration']['mode']=='protected' and report['mode_restoration']['paused'] is False,
            'Runner restoration not confirmed')
    result = dict(source_archive=archive.name, archive_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                  source_folder=prefix.rstrip('/'), started_at=report['started_at'], finished_at=report['finished_at'],
                  cases=rows, guard=guard, restoration=restoration,
                  total_requests=sum(r['submitted'] for r in rows),
                  total_accepted=sum(r['accepted'] for r in rows),
                  total_refused=sum(r['refused'] for r in rows),
                  total_model_objects_across_reset_cases=sum(r['objects'] for r in rows),
                  independent_audit_passed=True,
                  scope='Real Swarm services, modeled VM objects and resources, no VS Code attack measurement')
    output.mkdir(parents=True,exist_ok=True)
    (output/'count_audit.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    with (output/'count_cases.csv').open('w',encoding='utf-8-sig',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
    return result


if __name__ == '__main__':
    import argparse
    p=argparse.ArgumentParser();p.add_argument('archive');p.add_argument('--output',default='data')
    a=p.parse_args();d=audit_archive(a.archive,a.output)
    print(json.dumps({k:v for k,v in d.items() if k not in ('cases',)},ensure_ascii=False,indent=2))
