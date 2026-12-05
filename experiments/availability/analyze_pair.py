"""Independent recount. Never assumes protection improves the measured result."""
import hashlib,io,json,math,zipfile,sys
from pathlib import Path

def read_measurement(raw,condition,run_id):
    if len(raw)>8*1024**2:raise ValueError('Measurement archive too large')
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names=z.namelist()
        if len(set(names))!=len(names) or any('/' in x or '\\' in x or x.startswith('.') for x in names):raise ValueError('Unexpected archive member')
        if sum(x.file_size for x in z.infolist())>20*1024**2:raise ValueError('Expanded archive too large')
        config=json.loads(z.read('config.json'));summary=json.loads(z.read('summary.json'));ready=json.loads(z.read('ready.json'));done=json.loads(z.read('done.json'));system=json.loads(z.read('system.json'))
        prepared=json.loads(z.read('prepared.json'));go=json.loads(z.read('go.json'))
        receipt_hashes={name+'_sha256':hashlib.sha256(z.read(name+'.json')).hexdigest() for name in ('ready','done')}
        rows=[json.loads(line) for line in z.read('events.jsonl').decode('utf-8-sig').splitlines() if line.strip()]
    for data in (config,summary,ready,prepared):
        if data['run_id']!=run_id or data['condition']!=condition:raise ValueError('Measurement identity mismatch')
        if data.get('protocol')!='vscode-open-edit-save-v2':raise ValueError('Measurement protocol mismatch')
    if go.get('run_id')!=run_id or go.get('condition')!=condition:raise ValueError('Measurement start identity mismatch')
    if not config.get('wait_for_go') or prepared.get('warmup_operations')!=2 or prepared.get('preparation_scope')!='before additional VM load':raise ValueError('Editor preparation was not confirmed')
    if prepared.get('editor_version')!=ready.get('editor_version'):raise ValueError('Editor version changed after preparation')
    if done['run_id']!=run_id or config['probes']!=12 or config['period_ms']!=5000 or config['deadline_ms']!=2000:raise ValueError('Measurement protocol mismatch')
    if any(ready.get(k)!=config[k] for k in ('probes','period_ms','deadline_ms')):raise ValueError('Editor probe timing changed')
    if len(rows)!=12 or sorted(x['seq'] for x in rows)!=list(range(1,13)):raise ValueError('Missing or duplicate probe outcomes')
    if summary.get('measurement_valid') is not True or done['recorded_probes']!=12:raise ValueError('Instrument did not finish correctly')
    successful=0;latencies=[]
    for row in rows:
        if type(row['seq']) is not int or type(row.get('available')) is not bool:raise ValueError('Invalid outcome type')
        if row['status'] not in ('ok','late_completion','missed_deadline','previous_operation_pending','operation_error','timeout'):raise ValueError('Unknown probe status')
        elapsed=row.get('latency_ms')
        numeric=type(elapsed) in (int,float) and math.isfinite(elapsed) and elapsed>=0
        if elapsed is not None and not numeric:raise ValueError('Invalid latency')
        ok=row['status']=='ok' and numeric and elapsed<=2000
        if row.get('available')!=ok or (row['status']=='ok' and not ok):raise ValueError('Inconsistent probe outcome')
        successful+=ok
        if row['status'] in ('ok','late_completion') and isinstance(elapsed,(int,float)) and math.isfinite(elapsed):latencies.append(elapsed)
    latencies.sort()
    return {'condition':condition,'run_id':run_id,'planned':12,'within_2s':successful,'availability_percent':round(100*successful/12,2),'p95_ms':latencies[math.ceil(.95*len(latencies))-1] if latencies else None,'max_ms':max(latencies) if latencies else None,'editor_version':ready['editor_version'],'cpu_count':system.get('logical_processors'),'ram_bytes':system.get('ram_total_bytes'),'system':system,'rows':rows,'observation':{'ready':ready,'done':done,**receipt_hashes}}

def comparison(cases):
    a,b=cases
    if [a['condition'],b['condition']]!=['without_pattern','protected']:raise ValueError('Condition order mismatch')
    for key in ('editor_version','cpu_count','ram_bytes'):
        if a.get(key) is None or a[key]!=b.get(key):raise ValueError('Working VM configuration changed: '+key)
    delta=b['availability_percent']-a['availability_percent']
    if delta>0:conclusion='В этой паре доля операций VS Code, завершённых за 2 секунды, выше с паттерном.'
    elif delta==0:conclusion='В этой паре различие доли своевременных операций VS Code не выявлено. Квоты и задержки рассматриваются отдельно.'
    else:conclusion='В этой паре доля своевременных операций VS Code ниже с паттерном. Положительный эффект доступности не подтверждён.'
    return {'pilot_only':True,'availability_difference_pp':round(delta,2),'conclusion':conclusion,'scope':'VS Code API open/show/edit/save with disk-content verification; two matched 60-second conditions; no login or human UI perception metric'}

def analyze_folder(root):
    from evidence_review import interval_evidence,phase_evidence_ok,review_previous,POLICY
    root=Path(root);report=json.loads((root/'experiment.json').read_text());phases=report['phases']
    if len(phases)!=2 or [p['condition'] for p in phases]!=['without_pattern','protected']:raise ValueError('Both planned phases are required')
    if not report.get('protected_accounting_valid'):raise ValueError('SR accounting was not confirmed')
    cases=[]
    for phase,expected in zip(phases,[5,1]):
        evidence=phase.get('load_evidence',[])
        if phase.get('load_policy')==POLICY:
            if not phase_evidence_ok(phase) or len(phase.get('interval_load_evidence',[]))!=expected:
                raise ValueError('Guest interval counter evidence was not confirmed')
            if phase.get('recovered'):
                reviewed=review_previous(root/'baseline_source.zip',expected_sha256=phase['source_archive_sha256'])
                if reviewed['phase']['id']!=phase['id']:raise ValueError('Recovered baseline identity changed')
                with zipfile.ZipFile(root/'baseline_source.zip') as source:
                    if source.read(phase['archive'])!=(root/phase['archive']).read_bytes():raise ValueError('Recovered Windows archive was modified')
            else:
                rows=[json.loads(line) for line in (root/'guest_metrics.jsonl').read_text().splitlines() if line.strip()]
                for guest in phase['interval_load_evidence']:
                    checked=interval_evidence([r for r in rows if r['operation_id']==guest['operation_id']],phase['load_window_start_monotonic'],phase['load_window_end_monotonic'])
                    if not checked['interval_evidence_valid']:raise ValueError('Raw guest counters do not support the result')
        elif not phase.get('load_valid') or len(evidence)!=expected or not all(g['load_coverage_valid'] for g in evidence):raise ValueError('Guest load coverage was not confirmed')
        name=phase['archive']
        if Path(name).name!=name:raise ValueError('Invalid archive path')
        cases.append(read_measurement((root/name).read_bytes(),phase['condition'],phase['id']))
    result=comparison(cases)
    if report.get('recovery'):
        result['conclusion']=result['conclusion'].replace('В этой паре','В этих измерениях')
        result['separate_runs']=True
        result['baseline_quality_reviewed_after_collection']=True
    return {'cases':[{k:v for k,v in c.items() if k not in ('rows','system','observation')} for c in cases],'comparison':result,'recovery':report.get('recovery')}

if __name__=='__main__':
    print(json.dumps(analyze_folder(sys.argv[1]),ensure_ascii=False,indent=2))
