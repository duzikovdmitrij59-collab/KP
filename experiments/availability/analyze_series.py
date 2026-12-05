import csv
import hashlib
import html
import json
import math
from pathlib import Path
import statistics
import sys
import zipfile

from analyze_pair import read_measurement
from evidence_review import interval_evidence
from run_pair import RESOURCE, verify_ledger
from series_plan import PROTOCOL, phase_id, validate_plan


def artifact(root, phase, key):
    name = phase[key]
    if not isinstance(name, str) or Path(name).name != name or not name.startswith(phase['id']):
        raise ValueError('Invalid phase artifact: ' + key)
    return root / name


def inventory_map(rows):
    result = {v['id']: (v['name'], v['status']) for v in rows}
    if len(result) != len(rows):
        raise ValueError('Duplicate VM identity in inventory')
    return result


def host_cpu(root, phase, policy):
    start = phase['load_window_start_monotonic']
    end = start + policy['window_seconds']
    path = root / 'host_metrics.jsonl'
    samples = []
    if path.exists():
        for line in path.read_text().splitlines():
            try:row = json.loads(line)
            except json.JSONDecodeError:
                return {'valid':False,'mean_percent':None,'sample_count':len(samples),
                        'window_seconds':policy['window_seconds'],'reason':'malformed_host_telemetry'}
            at = row.get('monotonic')
            if type(at) not in (int, float) or not start <= at < end:
                continue
            value = row.get('cpu_busy_percent')
            if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 100:
                samples.append({'offset_seconds': at-start, 'cpu_busy_percent': value})
    times = [start] + [start+s['offset_seconds'] for s in samples] + [end]
    gaps = [b-a for a, b in zip(times, times[1:])]
    valid = (len(samples) >= policy['min_samples'] and
             all(b['offset_seconds'] > a['offset_seconds'] for a, b in zip(samples, samples[1:])) and
             max(gaps) <= policy['max_gap_seconds'])
    return {'valid': valid, 'sample_count': len(samples), 'window_seconds': policy['window_seconds'],
            'max_gap_seconds': max(gaps), 'samples': samples,
            'mean_percent': statistics.mean(s['cpu_busy_percent'] for s in samples) if valid else None}


def analyze_phase(root, phase, step, initial, plan):
    row = {**step, 'id': phase['id'], 'valid': False, 'measurement_valid': False, 'errors': []}
    try:
        if any(phase.get(k) != step[k] for k in ('key', 'kind', 'condition', 'repeat', 'vm_count')):
            raise ValueError('Recorded phase differs from the plan')
        raw = artifact(root, phase, 'archive').read_bytes()
        case = read_measurement(raw, step['condition'], phase['id'])
        row.update(measurement_valid=True, within_2s=case['within_2s'], planned=12,
                   availability_percent=case['availability_percent'], p95_ms=case['p95_ms'],
                   editor_version=case['editor_version'], cpu_count=case['cpu_count'],
                   ram_bytes=case['ram_bytes'], outcomes=case['rows'],
                   archive_sha256=hashlib.sha256(raw).hexdigest())
        if (type(case['cpu_count']) is not int or case['cpu_count'] <= 0 or
                type(case['ram_bytes']) not in (int,float) or not math.isfinite(case['ram_bytes']) or case['ram_bytes'] <= 0 or
                not isinstance(case['editor_version'],str) or not case['editor_version']):
            raise ValueError('Working VM configuration was not confirmed')
        with zipfile.ZipFile(artifact(root, phase, 'archive')) as z:
            cleanup = json.loads(z.read('editor_cleanup.json'))
        row['editor_cleanup_verified'] = cleanup.get('verified') is True
        if not row['editor_cleanup_verified']:
            raise ValueError('The isolated probe editor was not confirmed closed')
        proof = json.loads((root/(phase['id']+'_observed.json')).read_text())['observation']
        if any(case['observation'][k] != proof.get(k) for k in ('ready_sha256', 'done_sha256')):
            raise ValueError('Archive differs from the observation receipt')
        start = phase['load_window_start_monotonic']; end = phase['load_window_end_monotonic']
        if not all(type(v) in (int, float) and math.isfinite(v) for v in (start, end)) or end-start < 60:
            raise ValueError('The full observation interval was not confirmed')
        if not phase.get('observation_confirmed'):
            raise ValueError('Windows observation receipt is missing')
        before = json.loads(artifact(root, phase, 'inventory_file').read_text())
        active = [r for r in before['records'] if r['state'] != 'deleted']
        if len(active) != step['vm_count'] or before['active_records'] != step['vm_count']:
            raise ValueError('Actual number of load VMs differs from the plan')
        original = inventory_map(initial); inventory = inventory_map(before['inventory'])
        ids = {r['vm_id'] for r in active}
        if len(ids) != len(active) or set(inventory)-set(original) != ids or any(inventory.get(k) != v for k, v in original.items()):
            raise ValueError('Original VM inventory changed or an unaccounted VM appeared')
        row['vm_ids'] = sorted(ids)
        for r in active:
            actual = r.get('actual', {})
            if (r['state'] != 'running' or r['resource'] != RESOURCE or actual.get('memory_mib') != 512 or
                    actual.get('cpus') != 1 or actual.get('disk_mib') != 4096):
                raise ValueError('Load VM configuration was not confirmed')
        requests = json.loads(artifact(root, phase, 'requests_file').read_text())
        ledger = json.loads(artifact(root, phase, 'ledger_file').read_text())
        if step['condition'] == 'protected':
            admitted = requests['requests']
            if len(admitted) != 5 or sorted(x['http_status'] for x in admitted) != [202,409,409,409,409]:
                raise ValueError('Expected one admission and four quota refusals')
            if any(x['response'].get('reason') != 'quota_exceeded' for x in admitted if x['http_status'] == 409):
                raise ValueError('A refusal was not caused by the quota')
            op = next(x['response']['operation_id'] for x in admitted if x['http_status'] == 202)
            if op != active[0]['operation_id']:
                raise ValueError('Created VM differs from the admitted request')
            for b in requests['before_execution']['budgets']:
                if b['reserved'] != RESOURCE or any(b['allocated'].values()) or b['limits']['vm_count'] != 1:
                    raise ValueError('One reservation before execution was not confirmed')
            if {b['scope'] for b in requests['before_execution']['budgets']} != {'server','project:coursework'}:
                raise ValueError('Both reservation budgets are required')
            verify_ledger(ledger, op, active[0]['vm_id'])
            row.update(http_202=1, http_409=4)
        else:
            if len(requests) != step['vm_count'] or any(r['http_status'] != 202 or r['message']['resource'] != RESOURCE for r in requests):
                raise ValueError('Direct creation requests do not match the plan')
            if {r['message']['operation_id'] for r in requests} != {r['operation_id'] for r in active}:
                raise ValueError('Direct requests differ from the actual load VMs')
            if any(any(b[k].values()) for b in ledger['budgets'] for k in ('allocated','reserved')):
                raise ValueError('A direct/control phase retained reservations from a previous phase')
        metrics = root/'guest_metrics.jsonl'
        rows = [json.loads(s) for s in metrics.read_text().splitlines()] if metrics.exists() else []
        evidence = [{'operation_id': r['operation_id'], **interval_evidence(
            [v for v in rows if v['operation_id'] == r['operation_id']], start, end)} for r in active]
        row['guest_load_evidence'] = evidence
        if any(not e['interval_evidence_valid'] for e in evidence):
            raise ValueError('Guest interval CPU/memory evidence did not confirm the planned load')
        after = json.loads(artifact(root, phase, 'after_file').read_text())
        if after['active_records'] != 0 or inventory_map(after['inventory']) != original:
            raise ValueError('Cleanup did not restore the original VM inventory')
        row['host_cpu'] = host_cpu(root, phase, plan['host_cpu'])
        row['valid'] = True
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError, zipfile.BadZipFile) as error:
        row['errors'].append(str(error))
    return row


def analyze_folder(folder):
    root = Path(folder)
    report = json.loads((root/'experiment.json').read_text())
    if report.get('protocol') != PROTOCOL:
        raise ValueError('Not a repeated availability series')
    plan = json.loads((root/'plan.json').read_text())
    validate_plan(plan, report['plan_sha256'])
    if report.get('plan') != plan:
        raise ValueError('Embedded plan differs from the saved plan')
    steps = plan['phases']; phases = report['phases']
    if len(phases) > len(steps) or any(p.get('id') != phase_id(report['id'], s) for p,s in zip(phases, steps)):
        raise ValueError('Phase identities or execution order differ from the fixed plan')
    results = [analyze_phase(root, p, s, report['initial_inventory'], plan) for p,s in zip(phases, steps)]
    configurations = {(r.get('editor_version'),r.get('cpu_count'),r.get('ram_bytes')) for r in results if r['measurement_valid']}
    configuration_valid = len(configurations) == 1 and all(v is not None for c in configurations for v in c)
    previous_ids = set()
    for r in results:
        if previous_ids.intersection(r.get('vm_ids', [])):
            r['valid'] = False; r['errors'].append('A load VM was reused across independent phases')
        previous_ids.update(r.get('vm_ids', []))
    pairs = []
    for n in range(1,4):
        values = {r['condition']:r for r in results if r['kind'] == 'comparison' and r['repeat'] == n}
        valid = configuration_valid and len(values) == 2 and all(r['valid'] for r in values.values())
        pairs.append({'repeat':n, 'valid':valid,
                      'difference_pp': round(values['protected']['availability_percent']-values['without_pattern']['availability_percent'], 2) if valid else None})
    control_ok = bool(results and results[0]['valid'] and results[0].get('within_2s') == plan['control_required_within_2s'])
    complete = (len(results) == len(steps) and all(r['valid'] for r in results) and
                control_ok and configuration_valid and report.get('cleanup_complete') is True and not report.get('error'))
    main_valid = (control_ok and configuration_valid and all(p['valid'] for p in pairs) and
                  report.get('cleanup_complete') is True and not report.get('error'))
    groups = {}
    for mode in ('without_pattern','protected'):
        values = [r['availability_percent'] for r in results if r['kind'] == 'comparison' and r['condition'] == mode and r['valid']]
        groups[mode] = {'valid_repeats':len(values), 'availability_min_percent':min(values) if values else None,
                        'availability_median_percent':statistics.median(values) if values else None,
                        'availability_max_percent':max(values) if values else None}
    return {'protocol':PROTOCOL, 'series_id':report['id'], 'complete_and_valid':complete,
            'main_comparison_valid':main_valid,
            'control_ok':control_ok, 'configuration_valid':configuration_valid,
            'planned_phases':len(steps), 'recorded_phases':len(results), 'phases':results, 'pairs':pairs,
            'groups':groups, 'error':report.get('error'), 'cleanup_complete':report.get('cleanup_complete',False),
            'scope':'Three run-level pairs; operations inside a phase are not independent experimental repeats',
            'intermediate_point':'Exploratory: three VMs are measured once; this does not establish a safe maximum quota'}


def svg_plot(path, title, labels, points, ylabel):
    width=920; height=390; left=80; top=50; bottom=310; right=880
    out=[f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
         '<rect width="100%" height="100%" fill="white"/>',
         '<g font-family="Arial,sans-serif" font-size="15" fill="#222">',
         f'<text x="{left}" y="25">{html.escape(title)}</text>']
    for value in (0,25,50,75,100):
        y=bottom-(bottom-top)*value/100
        out += [f'<path d="M{left},{y}H{right}" stroke="#ddd"/>',f'<text x="{left-12}" y="{y+5}" text-anchor="end">{value}</text>']
    out.append(f'<text x="20" y="180" transform="rotate(-90 20 180)" text-anchor="middle">{html.escape(ylabel)}</text>')
    for i,label in enumerate(labels):
        x=left+(i+.5)*(right-left)/len(labels)
        out.append(f'<text x="{x}" y="345" text-anchor="middle">{html.escape(label)}</text>')
        for offset,value,color in points[i]:
            y=bottom-(bottom-top)*value/100
            out.append(f'<circle cx="{x+offset}" cy="{y}" r="7" fill="{color}" stroke="white"/>')
    out += ['</g></svg>'];path.write_text('\n'.join(out))


def write_report(root, report):
    root=Path(root); result=analyze_folder(root)
    (root/'series_summary.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    columns=['key','kind','repeat','condition','vm_count','valid','within_2s','planned','availability_percent','p95_ms']
    with (root/'series_summary.csv').open('w',newline='',encoding='utf-8-sig') as out:
        writer=csv.DictWriter(out,columns,extrasaction='ignore');writer.writeheader();writer.writerows(result['phases'])
    pts=[]
    for repeat in range(1,4):
        pts.append([(-13 if r['condition']=='without_pattern' else 13,r['availability_percent'],
                     '#444' if r['condition']=='without_pattern' else '#246399') for r in result['phases']
                    if r['kind']=='comparison' and r['repeat']==repeat and r['valid']])
    svg_plot(root/'availability_repeats.svg','Три сравнения: серый — без паттерна, синий — с паттерном',
             ['Повтор 1','Повтор 2','Повтор 3'],pts,'Операции за 2 секунды, %')
    pts=[]
    for count in (0,1,3,5):
        values=[r for r in result['phases'] if r['vm_count']==count and r['valid']]
        pts.append([((i-(len(values)-1)/2)*17,r['availability_percent'],'#246399' if count==1 else '#444') for i,r in enumerate(values)])
    svg_plot(root/'availability_load.svg','Отклик при разном числе ВМ; каждая точка — один замер',
             ['0 ВМ','1 ВМ, защита','3 ВМ, один замер','5 ВМ'],pts,'Операции за 2 секунды, %')
    body=[]
    for r in result['phases']:
        cpu=r.get('host_cpu',{});mean=cpu.get('mean_percent')
        status='валиден' if r['valid'] else 'невалиден: '+'; '.join(r['errors'])
        values=[r['label'],status,str(r.get('within_2s','—'))+'/12',
                '—' if r.get('p95_ms') is None else f"{r['p95_ms']:.1f}",
                'нет полных данных' if mean is None else f"{mean:.1f} % ({cpu['sample_count']} отсчётов)"]
        body.append('<tr>'+''.join('<td>'+html.escape(v)+'</td>' for v in values)+'</tr>')
    status='Серия полностью собрана и проверена' if result['complete_and_valid'] else 'Серия неполная или требует проверки'
    text='''<!doctype html><html lang="ru"><meta charset="utf-8"><title>Серия измерений VS Code</title>
<style>body{font:17px/1.5 Arial,sans-serif;max-width:1100px;margin:32px auto;padding:0 20px;color:#222}table{border-collapse:collapse;width:100%}td,th{border:1px solid #bbb;padding:9px;text-align:left}img{width:100%;height:auto}h1{font-size:27px}</style>'''
    text += '<h1>'+status+'</h1><p>Порог — 2000 мс, 12 запланированных операций за 60 секунд в каждом замере. Тайм-ауты входят в знаменатель.</p>'
    text += '<table><tr><th>Замер</th><th>Проверка данных</th><th>За 2 с</th><th>p95 завершений, мс</th><th>CPU Mac за первые 60 с</th></tr>'+''.join(body)+'</table>'
    text += '<p>p95 считается по завершившимся операциям; пропуски и тайм-ауты отдельно учитываются в доле своевременных операций. 12 операций внутри замера не считаются 12 независимыми экспериментами.</p>'
    text += '<img src="availability_repeats.svg" alt="Результаты трёх сравнений"><img src="availability_load.svg" alt="Отклик при разном числе ВМ">'
    text += '<p>Синий — режим с паттерном. Точка с тремя ВМ — предварительная: один замер. Она не устанавливает максимальную безопасную квоту.</p>'
    text += '<p>Исходные архивы Windows, квоты, снимки UTM и журналы сохранены рядом с отчётом. Невалидные замеры показаны в таблице и не включены в графики.</p>'
    if result['error']:text+='<p>Причина остановки: '+html.escape(result['error'])+'</p>'
    (root/'report.html').write_text(text+'</html>')
    return result


if __name__ == '__main__':
    folder=Path(sys.argv[1]);report=json.loads((folder/'experiment.json').read_text())
    result=write_report(folder,report)
    print(json.dumps({k:v for k,v in result.items() if k not in ('phases','groups')},ensure_ascii=False,indent=2))
