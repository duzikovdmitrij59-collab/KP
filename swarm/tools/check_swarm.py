#!/usr/bin/env python3
"""Exercise the protected model lab over its internal network; no Docker socket."""
import argparse
import csv
import hashlib
import json
import os
import platform
import socket
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from check_compose import (ComposeLab, GIB, check, concurrent_case, disk_case,
    equal_rules_case, replay_case)


def credential(name):
    if name in os.environ:
        return os.environ[name]
    path = os.environ.get(name + '_FILE', '/run/secrets/' + name.lower())
    value = Path(path).read_text().strip()
    if len(value) < 24:
        raise RuntimeError('Missing laboratory credential: ' + name)
    return value


class SwarmLab(ComposeLab):
    environment = 'Docker Swarm, internal overlay network'

    def __init__(self):
        self.keys = {name: credential(name) for name in ('USER_KEY', 'ATTACKER_KEY')}
        self.admin = credential('ADMIN_KEY')
        self.sd_url = os.environ.get('SD_URL', 'http://pattern_sd:8000')
        self.urls = {
            'sd': self.sd_url,
            'sr': os.environ.get('SR_URL', 'http://pattern_sr:8000'),
            'sv': os.environ.get('SV_URL', 'http://pattern_sv:8000'),
            'model-api': os.environ.get('API_URL', 'http://pattern_model-api:8000'),
        }

    def remote(self, service, method, path, body=None, admin=True):
        headers = {'Content-Type': 'application/json'}
        if admin:
            headers['Authorization'] = 'Bearer ' + self.admin
        data = json.dumps(body).encode() if body is not None else None
        req = Request(self.urls[service] + path, data=data, headers=headers, method=method)
        opener = build_opener(ProxyHandler({}))
        try:
            response = opener.open(req, timeout=20)
        except HTTPError as error:
            response = error
        with response:
            return {'http_status': response.code, 'response': json.loads(response.read())}

    def tasks(self, expected):
        result = {}
        opener = build_opener(ProxyHandler({}))
        for service in ('sd', 'sr', 'sv', 'model-api'):
            name = 'tasks.pattern_' + service
            addresses = sorted({r[4][0] for r in socket.getaddrinfo(name, 8000,
                family=socket.AF_INET, type=socket.SOCK_STREAM)})
            check(bool(addresses), 'No tasks discovered for ' + service)
            check(len(addresses) == (1 if service == 'model-api' else expected),
                'Waiting for the expected task count: ' + service)
            result[service] = []
            for address in addresses:
                with opener.open('http://' + address + ':8000/health/ready', timeout=5) as response:
                    check(response.code == 200, 'Task is not ready: ' + service)
                    result[service].append({'address': address, 'ready': json.loads(response.read())})
        return result


def write_report(folder, report):
    folder.mkdir(parents=True, exist_ok=True)
    data = json.dumps(report, ensure_ascii=False, indent=2) + '\n'
    (folder / 'swarm_results.json').write_text(data, encoding='utf-8')
    fields = ('case', 'mode', 'repetition', 'submitted', 'accepted', 'refused',
        'disk_gib', 'unique_operations', 'passed')
    with (folder / 'swarm_summary.csv').open('w', encoding='utf-8-sig', newline='') as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(report['checks'])
    (folder / 'SHA256.txt').write_text(hashlib.sha256(data.encode()).hexdigest() + '  swarm_results.json\n')


def main():
    parser = argparse.ArgumentParser(description='Protected model-lab checks over the Swarm overlay network')
    parser.add_argument('--results', type=Path, default=Path('/results'))
    parser.add_argument('--repetitions', type=int, default=3)
    parser.add_argument('--expected-replicas', type=int, choices=(1, 2), default=1)
    parser.add_argument('--readiness-only', action='store_true')
    parser.add_argument('--local-process-verification', action='store_true',
        help='Record local process validation honestly and skip Swarm task discovery')
    args = parser.parse_args()
    if not 1 <= args.repetitions <= 30:
        parser.error('--repetitions must be in 1..30')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ')
    folder = args.results / ('swarm_' + stamp)
    report = {
        'started_at': datetime.now(timezone.utc).isoformat(),
        'runner_environment': 'Local processes; NOT a Swarm run' if args.local_process_verification else SwarmLab.environment,
        'platform': platform.platform(), 'python': sys.version,
        'scope': 'Protected SD/SR/SV, PostgreSQL and persistent API model; no real VMs or Visual Studio probes',
        'repetitions': args.repetitions, 'readiness_only': args.readiness_only,
        'expected_replicas': args.expected_replicas,
        'checks': [], 'passed': False,
    }
    lab = None
    ready = False
    modified = False
    try:
        lab = SwarmLab()
        deadline = time.monotonic() + 150
        while True:
            try:
                report['health'] = lab.health()
                if not args.local_process_verification:
                    report['tasks'] = lab.tasks(args.expected_replicas)
                ready = True
                break
            except (OSError, ValueError, AssertionError):
                if time.monotonic() >= deadline:
                    raise RuntimeError('Readiness timeout; inspect docker stack ps and service logs') from None
                time.sleep(2)
        report['postgres_version'] = lab.snapshot()['postgres_version']
        check(lab.snapshot()['config']['mode'] == 'protected', 'Expected protected mode')
        if args.readiness_only:
            print('READY: all discovered service tasks are ready. No lab state was reset.', flush=True)
        else:
            jobs = []
            for repetition in range(1, args.repetitions + 1):
                jobs.extend([(disk_case, ('protected', repetition)),
                    (concurrent_case, ('protected', repetition))])
            jobs.extend([(equal_rules_case, ()), (replay_case, ())])
            for index, (function, parameters) in enumerate(jobs, 1):
                modified = True
                report['active_check'] = {'function': function.__name__, 'parameters': parameters}
                result = function(lab, *parameters)
                result['passed'] = True
                report['checks'].append(result)
                write_report(folder, report)
                print(f'[{index}/{len(jobs)}] PASS {result["case"]}: accepted={result["accepted"]}, refused={result["refused"]}', flush=True)
        report['passed'] = True
    except Exception as error:
        # Never include headers, private settings, subprocess output or credentials.
        report['error'] = type(error).__name__
        print('FAIL:', type(error).__name__, '- inspect the service logs and saved snapshots.', file=sys.stderr)
        if ready:
            try:
                report['failure_snapshot'] = lab.snapshot()
                report['failure_api'] = lab.api()
            except Exception:
                pass
    finally:
        if ready and modified:
            try:
                check(lab.snapshot()['config']['mode'] == 'protected', 'Unexpected mode')
                lab.call('sr', 'POST', '/lab/worker/resume')
                report['final_health'] = lab.health()
            except Exception:
                report['cleanup_error'] = 'Could not confirm protected mode and worker readiness'
                report['passed'] = False
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        write_report(folder, report)
    print(('PASS' if report['passed'] else 'FAIL') + ': ' + str(folder), flush=True)
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
