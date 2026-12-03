#!/usr/bin/env python3
"""Short paired count-quota experiment on the existing API MODEL in Swarm.

Reuses the previously delivered laboratory client, scenario and restoration.
It neither creates guest VMs nor estimates VS Code availability.
"""
import argparse
import csv
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from check_compose import check, concurrent_case, server
from check_swarm import SwarmLab
from compare_baseline import audit, pending, preflight, reset, restore_protected


def utc():
    return datetime.now(timezone.utc).isoformat()


def jobs(repetitions):
    for repetition in range(1, repetitions + 1):
        order = ('racy_count', 'protected') if repetition % 2 else ('protected', 'racy_count')
        for mode in order:
            yield mode, repetition


def save(folder, report):
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / 'count_scenario_results.json'
    temp = out.with_suffix('.tmp')
    temp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temp.replace(out)
    fields = ('case', 'mode', 'repetition', 'submitted', 'accepted', 'refused', 'objects',
              'count_limit', 'reserved_before_execution', 'allocated_after_execution',
              'count_excess', 'duration_s', 'passed')
    with (folder / 'count_scenario_summary.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(report['checks'])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, default=Path('/results'))
    parser.add_argument('--expected-replicas', type=int, choices=(1, 2), default=2)
    parser.add_argument('--repetitions', type=int, choices=(1, 2, 3), default=3)
    parser.add_argument('--preflight-only', action='store_true')
    parser.add_argument('--restore-only', action='store_true')
    args = parser.parse_args(argv)
    if args.restore_only:
        result = restore_protected()
        (args.results / 'count_mode_restoration.json').write_text(
            json.dumps(result, indent=2) + '\n', encoding='utf-8')
        print('Protected mode restored; workers resumed; no request or budget erased.', flush=True)
        return 0
    lab = SwarmLab()
    ready, original, original_api = preflight(lab, args.expected_replicas)
    if args.preflight_only:
        print('READY: real Swarm, API MODEL, protected mode, no unfinished operations.', flush=True)
        return 0
    check(not (args.results / 'count_scenario_results.json').exists(), 'Use a new result directory')
    report = {
        'started_at': utc(), 'environment': 'Docker Swarm', 'scope': 'API MODEL',
        'real_extra_vms': False, 'vscode_under_attack_measured': False,
        'baseline_definition': 'racy_count reads allocated count before synchronized admission; pending grants do not exclude later admissions',
        'protected_definition': 'allocated plus reserved resources checked under shared database locks',
        'purpose': 'Paired test of scenario C2; disk comparison and sustained load already recorded separately',
        'readiness': ready, 'original_snapshot': original, 'original_api': original_api,
        'checks': [], 'passed': False, 'repetitions': args.repetitions,
    }
    modified = False
    try:
        for mode, repetition in jobs(args.repetitions):
            check(not pending(lab.snapshot()), 'Previous operations must finish before resetting the model')
            report['active_check'] = {'case': 'concurrent', 'mode': mode, 'repetition': repetition}
            save(args.results, report)
            modified = True
            start = time.monotonic()
            print('START %s/%s: %s, repeat %s' %
                  (len(report['checks']) + 1, 2 * args.repetitions, mode, repetition), flush=True)
            # Existing, already delivered scenario: 24 simultaneous requests from
            # both actors; workers paused only during the admission burst.
            result = concurrent_case(lab, mode, repetition)
            after = result['after_execution']
            result['budget_excess'] = audit(after, result['api'], mode)
            before_server = server(result['before_execution'])
            after_server = server(after)
            result.update(
                objects=len(result['api']['objects']), count_limit=after_server['limits']['vm_count'],
                reserved_before_execution=before_server['reserved']['vm_count'],
                allocated_after_execution=after_server['allocated']['vm_count'],
                count_excess=max(0, after_server['allocated']['vm_count'] - after_server['limits']['vm_count']),
                duration_s=round(time.monotonic() - start, 3), passed=True,
            )
            report['checks'].append(result)
            save(args.results, report)
            print('RECORDED: accepted=%s, refused=%s, model objects=%s, limit=%s' %
                  (result['accepted'], result['refused'], result['objects'], result['count_limit']), flush=True)
        report['passed'] = True
    except Exception as error:
        report['error'] = type(error).__name__
        print('INCOMPLETE: ' + type(error).__name__ + '; keep the result directory.', flush=True)
    finally:
        if modified:
            try:
                final = lab.snapshot()
                report['final_before_cleanup'] = final
                report['final_api_before_cleanup'] = lab.api()
                if report['passed'] and not pending(final):
                    budgets = {b['scope']: b for b in original['budgets']}
                    reset(lab, budgets['server']['limits'], 'protected',
                          budgets['project:coursework']['limits'], original['config']['rate_limit'])
                    report['cleanup'] = 'Original protected budgets restored; saved experiments retained; final model objects cleared'
                else:
                    report['cleanup'] = 'Requests, objects and reservations retained for inspection'
            except Exception as error:
                report['cleanup_error'] = type(error).__name__
                report['passed'] = False
            try:
                report['mode_restoration'] = restore_protected()
            except Exception as error:
                report['restoration_error'] = type(error).__name__
                report['passed'] = False
        report['finished_at'] = utc()
        save(args.results, report)
    print(('COMPLETE: ' if report['passed'] else 'INCOMPLETE: ') + str(args.results), flush=True)
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
