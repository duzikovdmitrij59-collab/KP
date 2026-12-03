#!/usr/bin/env python3
"""Bounded HTTP workload for the isolated v34 MODEL lab; stdlib only.

Each client sends at most one unique request per second and never overlaps
its own calls. Missed slots are skipped. Warm-up traffic stays in the ledger
until the case drains; the laboratory is reset between cases, never mid-case.
"""
import argparse
import csv
import hashlib
import json
import math
import os
import platform
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from check_compose import GIB, check, payload
from check_swarm import SwarmLab

PENDING = {'admitted', 'executing', 'unknown'}
RESOURCE = {'vm_count': 1, 'disk_bytes': 4 * GIB, 'ram_mib': 256, 'cpu_mcpu': 500}


def utc(stamp=None):
    return datetime.fromtimestamp(time.time() if stamp is None else stamp, timezone.utc).isoformat()


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def percentile(values, p):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[max(0, math.ceil(len(ordered) * p) - 1)], 3)


def pending(snapshot):
    return sum(row['state'] in PENDING for row in snapshot['requests'])


def wait_drained(lab, timeout):
    deadline = time.monotonic() + timeout
    # Two quiet observations also let admission handlers finish after a client
    # disconnects. HTTP timeouts remain recorded as errors, not successes.
    previous = None
    while True:
        snapshot = lab.snapshot()
        signature = (len(snapshot['requests']), len(snapshot['events']))
        if pending(snapshot) == 0 and signature == previous:
            return snapshot
        previous = signature if not pending(snapshot) else None
        if time.monotonic() >= deadline:
            return snapshot
        time.sleep(2)


def audit_accounting(snapshot, api):
    errors = []
    totals = {kind: {key: 0 for key in RESOURCE} for kind in ('allocated', 'reserved')}
    rows = {row['id']: row for row in snapshot['requests']}
    for row in rows.values():
        if row['held'] in totals:
            for key in RESOURCE:
                totals[row['held']][key] += row['resource'][key]
    for budget in snapshot['budgets']:
        for key in RESOURCE:
            a, r, lim = [budget[kind][key] for kind in ('allocated', 'reserved', 'limits')]
            if not (a >= 0 and r >= 0 and a + r <= lim):
                errors.append('budget_invariant:' + budget['scope'] + ':' + key)
            if a != totals['allocated'][key] or r != totals['reserved'][key]:
                errors.append('ledger_sum:' + budget['scope'] + ':' + key)
    objects = api['objects']
    identifiers = [obj['operation_id'] for obj in objects]
    identifier_set = set(identifiers)
    if len(identifiers) != len(identifier_set):
        errors.append('duplicate_model_object')
    for obj in objects:
        row = rows.get(obj['operation_id'])
        if not row or row['state'] == 'rejected' or obj['resource'] != row['resource']:
            errors.append('object_without_matching_admission')
    for row in rows.values():
        if row['state'] == 'completed' and row['id'] not in identifier_set:
            errors.append('completed_without_object')
    if any(attempt['calls'] != 1 for attempt in api['attempts']):
        errors.append('repeated_create_call')
    return sorted(set(errors))


def reset_model(lab, limit, project_limit=None, rate_limit=100000):
    check(not pending(lab.snapshot()), 'Pending operations retained; do not reset this run')
    lab.call('sr', 'POST', '/lab/worker/pause')
    check(not pending(lab.snapshot()), 'An operation appeared during reset preparation')
    body = {'limit': limit, 'project_limit': project_limit or limit,
            'mode': 'protected', 'paused': True, 'rate_limit': rate_limit}
    lab.call('sr', 'POST', '/lab/reset', body)
    lab.call('model-api', 'POST', '/lab/reset', {'fault': 'none'})


def readiness(lab, replicas, local=False):
    deadline = time.monotonic() + 150
    while True:
        try:
            health = lab.health()
            tasks = {} if local else lab.tasks(replicas)
            check(lab.snapshot()['config']['mode'] == 'protected', 'Expected protected mode')
            return {'health': health, 'tasks': tasks}
        except (OSError, ValueError, AssertionError):
            if time.monotonic() >= deadline:
                raise RuntimeError('Service readiness timeout') from None
            time.sleep(2)


def workload(lab, clients, warmup, duration, folder):
    period = 1.0
    total = warmup + duration
    maximum = math.ceil(total) * clients
    check(maximum <= 9500, 'Workload exceeds the bounded model capacity')
    capacity = maximum + 100
    limit = {key: value * capacity for key, value in RESOURCE.items()}
    reset_model(lab, limit)
    before = lab.snapshot()
    write_json(folder / 'before.json', before)
    lab.call('sr', 'POST', '/lab/worker/resume')
    origin = time.monotonic() + .25
    wall_origin = time.time() + (origin - time.monotonic())
    lock = threading.Lock()
    stop = threading.Event()
    records = []
    raw = (folder / 'requests.jsonl').open('w', encoding='utf-8')

    def client(index):
        slot = 0
        offset = index / clients
        while True:
            if stop.is_set():
                return
            due = origin + offset + slot * period
            if due >= origin + total:
                return
            delay = due - time.monotonic()
            if delay > 0:
                if stop.wait(delay):
                    return
            start = time.monotonic()
            if start >= origin + total:
                return
            body = payload()
            stamp = time.time()
            record = {'client': index + 1, 'slot': slot, 'request_id': body['request_id'],
                      'phase': 'warmup' if start < origin + warmup else 'measure',
                      'started_at': utc(stamp), 'started_epoch': stamp,
                      'elapsed_s': round(start - origin, 6),
                      'schedule_delay_ms': round(max(0, start - due) * 1000, 3)}
            try:
                response = lab.submit(body)
                record.update(http_status=response['http_status'],
                              response=response['response'], client_ms=response['client_ms'])
            except (OSError, ValueError) as error:
                record.update(http_status=0, response=None, error=type(error).__name__,
                              client_ms=round((time.monotonic() - start) * 1000, 3))
            record['finished_epoch'] = time.time()
            record['finished_at'] = utc(record['finished_epoch'])
            record['finished_elapsed_s'] = round(time.monotonic() - origin, 6)
            with lock:
                records.append(record)
                raw.write(json.dumps(record, ensure_ascii=False) + '\n')
                raw.flush()
            # Do not replay missed schedule slots as a burst.
            slot = max(slot + 1, math.ceil((time.monotonic() - origin - offset) / period))

    try:
        with ThreadPoolExecutor(max_workers=clients) as pool:
            try:
                list(pool.map(client, range(clients)))
            except BaseException:
                stop.set()
                raise
    finally:
        raw.close()
    return records, wall_origin, limit


def summarize(records, snapshot, api, wall_origin, clients, warmup, duration):
    measured = [r for r in records if r['phase'] == 'measure']
    codes = Counter(str(r['http_status']) for r in measured)
    cohort = {r['response']['operation_id'] for r in measured
              if r['http_status'] == 202 and isinstance(r.get('response'), dict)
              and r['response'].get('operation_id')}
    first = {}
    completed = {}
    states_at_end = {}
    start, end = wall_origin + warmup, wall_origin + warmup + duration
    for event in snapshot['events']:
        moment = datetime.fromisoformat(event['at']).timestamp()
        if moment < end:
            states_at_end[event['operation_id']] = event['state']
        if event['state'] == 'admitted':
            first.setdefault(event['operation_id'], moment)
        if event['state'] == 'completed':
            completed.setdefault(event['operation_id'], moment)
    delays = [(completed[op] - first[op]) * 1000 for op in cohort if op in completed and op in first]
    response_window = [r for r in records if start <= r['finished_epoch'] < end]
    latencies = [r['client_ms'] for r in measured if r['http_status'] != 0]
    accepted_latencies = [r['client_ms'] for r in measured if r['http_status'] == 202]
    states = Counter(row['state'] for row in snapshot['requests'])
    errors = audit_accounting(snapshot, api)
    all_codes = Counter(str(r['http_status']) for r in records)
    acknowledged = {r['response']['operation_id'] for r in records
                    if r['http_status'] == 202 and isinstance(r.get('response'), dict)
                    and r['response'].get('operation_id')}
    ledger_ids = {r['id'] for r in snapshot['requests']}
    if set(all_codes) != {'202'}:
        errors.append('unexpected_http_or_transport_result')
    if len(acknowledged) != len(records) or ledger_ids != acknowledged:
        errors.append('admission_acknowledgements_do_not_match_ledger')
    if pending(snapshot):
        errors.append('unfinished_operations_after_drain')
    if any(row['state'] != 'completed' for row in snapshot['requests']):
        errors.append('non_completed_operation')
    return {'clients': clients, 'offered_max_rps': clients, 'warmup_s': warmup,
            'measurement_s': duration, 'measurement_start': utc(start), 'measurement_end': utc(end),
            'measured_calls_started': len(measured), 'all_calls_started': len(records),
            'measured_http_statuses': dict(codes), 'all_http_statuses': dict(all_codes),
            'initiated_rps': round(len(measured) / duration, 4),
            'response_rps_in_window': round(len(response_window) / duration, 4),
            'accepted_response_rps_in_window': round(sum(r['http_status'] == 202 for r in response_window) / duration, 4),
            'completed_ops_rps_in_window': round(sum(start <= t < end for t in completed.values()) / duration, 4),
            'http_latency_ms_p50': percentile(latencies, .5), 'http_latency_ms_p95': percentile(latencies, .95),
            'http_202_latency_ms_p95': percentile(accepted_latencies, .95),
            'schedule_delay_ms_p95': percentile([r['schedule_delay_ms'] for r in measured], .95),
            'admission_to_completed_ms_p50': percentile(delays, .5),
            'admission_to_completed_ms_p95': percentile(delays, .95),
            'measured_unique_admitted': len(cohort), 'measured_cohort_completed': len(delays),
            'measured_cohort_censored': len(cohort - set(completed)),
            'final_states': dict(states), 'pending_after_drain': pending(snapshot),
            'pending_at_measurement_end': sum(state in PENDING for state in states_at_end.values()),
            'objects': len(api['objects']), 'creation_calls': sum(a['calls'] for a in api['attempts']),
            'errors': sorted(set(errors)), 'passed': not errors}


def seal(folder):
    lines = []
    for path in sorted(folder.rglob('*')):
        if path.is_file() and path.name != 'SHA256.txt':
            lines.append(hashlib.sha256(path.read_bytes()).hexdigest() + '  ' + str(path.relative_to(folder)))
    (folder / 'SHA256.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, required=True)
    parser.add_argument('--clients', type=int, nargs='+', choices=(1, 8, 24), default=[1, 8, 24])
    parser.add_argument('--warmup', type=float, default=60)
    parser.add_argument('--duration', type=float, default=180)
    parser.add_argument('--drain-timeout', type=float, default=300)
    parser.add_argument('--cooldown', type=float, default=15)
    parser.add_argument('--repetitions', type=int, default=3)
    parser.add_argument('--repetition-start', type=int, default=1)
    parser.add_argument('--expected-replicas', type=int, choices=(1, 2), required=True)
    parser.add_argument('--local-process-verification', action='store_true')
    args = parser.parse_args()
    if not (0 <= args.warmup <= 120 and 1 <= args.duration <= 240 and
            args.warmup + args.duration <= 360 and 1 <= args.repetitions <= 3 and
            1 <= args.repetition_start <= 3 and 0 <= args.cooldown <= 60 and
            2 <= args.drain_timeout <= 600 and len(set(args.clients)) == len(args.clients)):
        parser.error('Invalid bounded laboratory timing or repetitions')
    args.results.mkdir(parents=True, exist_ok=True)
    if (args.results / 'load_report.json').exists():
        parser.error('Use an empty results directory')
    report = {'started_at': utc(), 'scope': 'Isolated protected API model; no real VMs or Visual Studio probes',
              'environment': 'Local HTTP processes; NOT Swarm' if args.local_process_verification else 'Docker Swarm',
              'platform': platform.platform(), 'expected_replicas': args.expected_replicas,
              'client_mode': 'At most 1 new request/s per sequential client; missed slots skipped',
              'warmup_s': args.warmup, 'duration_s': args.duration, 'cases': [], 'passed': False}
    lab = None
    original = None
    modified = False
    try:
        lab = SwarmLab()
        report['readiness'] = readiness(lab, args.expected_replicas, args.local_process_verification)
        original = lab.snapshot()
        write_json(args.results / 'original_before_reset.json', original)
        write_json(args.results / 'original_api_before_reset.json', lab.api())
        if pending(original):
            report['failure_reason'] = 'Previous operations remain pending; no state reset was attempted'
            raise RuntimeError('Previous operations remain pending')
        for repetition in range(args.repetition_start, args.repetition_start + args.repetitions):
            for clients in args.clients:
                ready = readiness(lab, args.expected_replicas, args.local_process_verification)
                folder = args.results / f'c{clients:02d}_rep{repetition}'
                folder.mkdir()
                write_json(folder / 'readiness.json', ready)
                case = {'repetition': repetition, 'clients': clients, 'started_at': utc()}
                modified = True
                print(f'START replicas={args.expected_replicas}, clients={clients}, repetition={repetition}', flush=True)
                records, origin, limit = workload(lab, clients, args.warmup, args.duration, folder)
                after = wait_drained(lab, args.drain_timeout)
                api = lab.api()
                write_json(folder / 'after.json', after)
                write_json(folder / 'api.json', api)
                case.update(summarize(records, after, api, origin, clients, args.warmup, args.duration))
                case.update(workload_started_at=utc(origin), limits=limit, finished_at=utc())
                write_json(folder / 'summary.json', case)
                report['cases'].append(case)
                write_json(args.results / 'load_report.json', report)
                print(f'{"PASS" if case["passed"] else "FAIL"} clients={clients}, HTTP={case["measured_http_statuses"]}, pending={case["pending_after_drain"]}', flush=True)
                if not case['passed']:
                    raise RuntimeError('Case failed; retained evidence must be inspected before further resets')
                if args.cooldown:
                    time.sleep(args.cooldown)
        report['passed'] = True
    except Exception as error:
        report['error'] = type(error).__name__
        print('FAIL:', type(error).__name__, '- inspect the saved report; no automatic retry.', flush=True)
    finally:
        if lab is not None and modified:
            try:
                final = lab.snapshot()
                write_json(args.results / 'final_before_cleanup.json', final)
                write_json(args.results / 'final_api_before_cleanup.json', lab.api())
                if report['passed'] and original is not None and not pending(final):
                    budgets = {b['scope']: b for b in original['budgets']}
                    reset_model(lab, budgets['server']['limits'], budgets['project:coursework']['limits'],
                                original['config']['rate_limit'])
                    lab.call('sr', 'POST', '/lab/worker/' + ('pause' if original['config']['paused'] else 'resume'))
                    report['cleanup'] = 'Original protected limits restored; model objects and test requests cleared'
                else:
                    lab.call('sr', 'POST', '/lab/worker/resume')
                    report['cleanup'] = 'Evidence and reservations retained; protected workers resumed'
            except Exception as error:
                report['cleanup_error'] = type(error).__name__
                report['passed'] = False
        report['finished_at'] = utc()
        write_json(args.results / 'load_report.json', report)
        if report['cases']:
            fields = ['repetition', 'clients', 'measured_calls_started', 'initiated_rps',
                      'accepted_response_rps_in_window', 'completed_ops_rps_in_window',
                      'http_latency_ms_p50', 'http_latency_ms_p95', 'http_202_latency_ms_p95',
                      'admission_to_completed_ms_p50', 'admission_to_completed_ms_p95',
                      'measured_cohort_censored', 'pending_after_drain', 'passed']
            with (args.results / 'load_summary.csv').open('w', encoding='utf-8-sig', newline='') as file:
                writer = csv.DictWriter(file, fieldnames=fields, extrasaction='ignore')
                writer.writeheader(); writer.writerows(report['cases'])
        seal(args.results)
    print(('PASS: ' if report['passed'] else 'FAIL: ') + str(args.results), flush=True)
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
