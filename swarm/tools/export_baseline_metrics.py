#!/usr/bin/env python3
"""Export existing Prometheus selectors for a baseline-comparison protocol."""
import argparse
import math
import time
from datetime import datetime,timezone
from pathlib import Path
from export_swarm_metrics import QUERIES,get_json
from load_swarm import seal,utc,write_json
import json


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results',type=Path,required=True)
    parser.add_argument('--prometheus-url',default='http://127.0.0.1:9090')
    args=parser.parse_args()
    report=json.loads((args.results/'baseline_results.json').read_text())
    start=math.floor((datetime.fromisoformat(report['started_at']).timestamp()-30)/5)*5
    end=min(time.time(),math.ceil(datetime.fromisoformat(report['finished_at']).timestamp()/5)*5)
    folder=args.results/('metrics_'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ'))
    folder.mkdir()
    index={'collected_at':utc(),'start':utc(start),'end':utc(end),'step_s':5,
           'source':'baseline_results.json','queries':{},'warnings':[],'passed':True,
           'format':'Prometheus query_range on a 5-second grid; original scrape timestamps exported separately'}
    try:
        if get_json(args.prometheus_url,'/api/v1/query',{'query':'up'}).get('status')!='success':
            raise RuntimeError('Prometheus query API not ready')
        for name,query in QUERIES.items():
            try:
                result=get_json(args.prometheus_url,'/api/v1/query_range',{'query':query,'start':start,'end':end,'step':5})
                write_json(folder/(name+'.json'),result)
                count=len(result.get('data',{}).get('result',[]))
                good=result.get('status')=='success' and count>0
                index['queries'][name]={'expression':query,'series':count,'passed':good}
                if not good:index['passed']=False;index['warnings'].append(name+': missing series')
            except Exception as error:
                index['passed']=False;index['queries'][name]={'error':type(error).__name__}
        write_json(folder/'targets_at_export.json',get_json(args.prometheus_url,'/api/v1/targets'))
    except Exception as error:
        index.update(passed=False,error=type(error).__name__)
    write_json(folder/'index.json',index);seal(folder);seal(args.results)
    print(('METRICS SAVED: ' if index['passed'] else 'METRICS INCOMPLETE: ')+str(folder),flush=True)
    return 0 if index['passed'] else 2


if __name__=='__main__':raise SystemExit(main())
