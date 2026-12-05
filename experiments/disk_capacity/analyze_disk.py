import json
from pathlib import Path
import sys
from protocol import PROTOCOL, plan, digest, validate_volume, validate_admission, validate_load, summarize_measurement


def analyze_folder(folder):
    root=Path(folder)
    read=lambda name:json.loads((root/name).read_text(encoding='utf-8-sig'))
    report=read('experiment.json');saved_plan=read('plan.json')
    first=saved_plan['phases'][1]['condition']
    if saved_plan!=plan(first)or report['plan']!=saved_plan or report['plan_sha256']!=digest(saved_plan):
        raise ValueError('The fixed plan differs from the collected plan')
    if report['protocol']!=PROTOCOL or len(report['phases'])!=8:
        raise ValueError('The native series is incomplete')
    system=read('windows_system.json');volume=system['pool'];validate_volume(volume)
    records=[];editor_versions=set()
    for step,record in zip(saved_plan['phases'],report['phases']):
        identity=step['key']+'_'+report['id']
        if record['id']!=identity or any(record[k]!=v for k,v in step.items()):
            raise ValueError('Phase identity or order differs from the plan')
        admission=read('sr_'+identity+'.json')
        if digest(admission)!=digest(record['admission']):raise ValueError('SR receipt differs from the collected report')
        operations=validate_admission(admission,step['condition'])if step['kind']=='comparison'else[]
        if step['kind']!='comparison'and(admission['requests']or any(any(b[k].values())for b in admission['snapshot']['budgets']for k in('allocated','reserved'))):
            raise ValueError('Control has nonempty resource accounting')
        load=read(identity+'_loaded.json');result=read(identity+'_result.json');prepared=read(identity+'_prepared.json')
        if digest(load)!=digest(result['load'])or digest(load)!=digest(record['load'])or digest(prepared)!=digest(result['prepared']):
            raise ValueError('Original Windows receipts differ')
        validate_load(load,{**step,'id':identity},operations,volume)
        validate_load({**load,'volume':result['volume_at_end']},{**step,'id':identity},operations,volume)
        metrics=summarize_measurement(result,{'id':identity})
        if metrics!=record['measurement']:raise ValueError('The summarized outcomes differ from the raw operations')
        if step['kind']in('control','recovery')and metrics['within_2s']!=12:
            raise ValueError('Unloaded control or recovery failed')
        editor_versions.add(prepared['editor_version'])
        cleaned=read(identity+'_cleaned.json');validate_volume(cleaned['volume'])
        if cleaned['verified']is not True or cleaned['volume']['serial']!=volume['serial']or abs(cleaned['volume']['free_bytes']-volume['free_bytes'])>8*1024**2:
            raise ValueError('The original free space did not return')
        records.append({'key':step['key'],**metrics,'free_bytes':load['volume']['free_bytes'],
                        'admitted_disk_files':len(operations),'disk_full_observed':step['condition']=='without_pattern'})
    if len(editor_versions)!=1:raise ValueError('The editor version changed')
    original=read('sr_original.json')['snapshot'];restored=read('sr_restored.json')
    if original['budgets']!=restored['budgets']or original['config']!=restored['config']or restored['requests']:
        raise ValueError('SR settings were not restored')
    finished=read('windows_finished.json')
    if not finished['cleanup']['verified']or not finished['cleanup']['vhd_removed']or finished['error']or report.get('error')or report['cleanup_complete']is not True:
        raise ValueError('Cleanup or final collection failed')
    return {'protocol':PROTOCOL,'id':report['id'],'complete_and_valid':True,'scope':saved_plan['scope'],
            'phases':records,'editor_version':next(iter(editor_versions)),'cleanup_complete':True}


if __name__=='__main__':
    value=analyze_folder(sys.argv[1])
    print(json.dumps(value,ensure_ascii=False,indent=2))
