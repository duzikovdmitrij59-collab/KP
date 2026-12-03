"""Independently verify one Windows VS Code probe archive (standard library)."""
import argparse
import json
import math
import zipfile
from collections import Counter
from pathlib import Path


def analyze(source):
    source=Path(source)
    archive=zipfile.ZipFile(source) if source.is_file() else None
    def read(name,optional=False):
        try:
            raw=archive.read(name) if archive else (source/name).read_bytes()
            return raw.decode('utf-8-sig')
        except (KeyError,FileNotFoundError):
            if optional:return None
            raise
    try:
        config=json.loads(read('config.json'))
        summary=json.loads(read('summary.json'))
        raw_events=read('events.jsonl',optional=True) or ''
        rows=[json.loads(line) for line in raw_events.splitlines() if line.strip()]
        count=config['probes'];deadline=config['deadline_ms'];period=config['period_ms']
        assert config['protocol']=='vscode-open-edit-save-v1' and config['condition']=='baseline'
        assert isinstance(count,int) and 1<=count<=200 and 0<deadline<period
        by_seq={}
        for row in rows:
            seq=row['seq']
            assert isinstance(seq,int) and 1<=seq<=count and seq not in by_seq,'Invalid/duplicate probe number'
            assert row['planned_offset_ms']==(seq-1)*period
            assert row['status'] in {'ok','timeout','previous_operation_pending','missed_deadline','operation_error','late_completion'}
            assert row['available']==(row['status']=='ok')
            assert row['start_delay_ms']>=0
            latency=row.get('latency_ms')
            if row['status']=='ok':assert latency is not None and 0<=latency<=deadline
            if row['status']=='late_completion':assert latency>deadline
            by_seq[seq]=row
        good=sum(row['available'] for row in rows)
        missing=count-len(rows)
        latencies=sorted(row['latency_ms'] for row in rows if row['status'] in {'ok','late_completion'})
        p95=round(latencies[math.ceil(.95*len(latencies))-1],3) if latencies else None
        assert summary['planned_probes']==count and summary['recorded_probes']==len(rows)
        assert summary['successful_within_deadline']==good
        assert summary['not_confirmed_within_deadline']==count-good
        assert summary['missing_outcomes']==missing
        assert abs(summary['confirmation_percent']-100*good/count)<=.0051
        observed_p95=summary['completed_operation_p95_ms']
        assert (observed_p95 is None and p95 is None) or (observed_p95 is not None and p95 is not None and abs(observed_p95-p95)<.0011)
        ready_text=read('ready.json',optional=True);done_text=read('done.json',optional=True)
        ready=json.loads(ready_text) if ready_text else None
        done=json.loads(done_text) if done_text else None
        if ready:
            assert ready['run_id']==config['run_id']
            assert (ready['probes'],ready['deadline_ms'],ready['period_ms'])==(count,deadline,period)
        if done:
            assert done['run_id']==config['run_id'] and done['recorded_probes']==count
        valid=bool(ready and done and not missing and not read('fatal.json',optional=True)
                   and not summary['instrumentation_errors'])
        assert summary['measurement_valid']==valid,'Incorrect validity classification'
        return {'run_id':config['run_id'],'condition':'baseline','planned_probes':count,
                'confirmed_within_deadline':good,'not_confirmed':count-good,
                'missing_outcomes':missing,'confirmation_percent':round(100*good/count,2),
                'completed_operation_p95_ms':p95,'deadline_ms':deadline,'period_ms':period,
                'statuses':dict(Counter(row['status'] for row in rows)),
                'measurement_valid':valid,'editor_version':ready.get('editor_version') if ready else None}
    finally:
        if archive:archive.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path)
    args=parser.parse_args()
    print(json.dumps(analyze(args.source),ensure_ascii=False,indent=2))
