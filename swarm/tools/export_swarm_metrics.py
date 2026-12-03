#!/usr/bin/env python3
"""Save Prometheus range-query results for the exact protocol time window."""
import argparse
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

from load_swarm import seal, utc, write_json

QUERIES = {
    'targets_up': 'up',
    'scrape_timestamps': 'timestamp(up)',
    'services': 'pattern_service_info',
    'http_counts': 'pattern_http_requests_total',
    'http_latency_buckets': 'pattern_http_request_duration_seconds_bucket',
    'http_latency_sum': 'pattern_http_request_duration_seconds_sum',
    'http_latency_count': 'pattern_http_request_duration_seconds_count',
    'worker_outcomes': 'pattern_worker_attempts_total',
    'ledger_up': 'pattern_ledger_up',
    'budgets': 'pattern_budget_value',
    'request_states': 'pattern_requests_in_state',
    'oldest_pending': 'pattern_oldest_pending_seconds',
    'node_names': 'node_uname_info',
    'cpu_seconds': 'node_cpu_seconds_total',
    'memory_available': 'node_memory_MemAvailable_bytes',
    'memory_total': 'node_memory_MemTotal_bytes',
    'root_disk_available': 'node_filesystem_avail_bytes{mountpoint="/"}',
    'node_cpu_percent': '100 * (1 - avg by(instance)(rate(node_cpu_seconds_total{mode="idle"}[1m]))) * on(instance) group_left(nodename) node_uname_info',
}


def get_json(base, path, params=None):
    url = base.rstrip('/') + path
    if params:
        url += '?' + urlencode(params)
    with build_opener(ProxyHandler({})).open(url, timeout=30) as response:
        return json.load(response)


def report_window(root):
    intervals = []
    for name in ('load_report.json', 'swarm_results.json'):
        for path in root.rglob(name):
            data = json.loads(path.read_text())
            environment = data.get('environment', data.get('runner_environment', ''))
            if environment != 'Docker Swarm' and not environment.startswith('Docker Swarm,'):
                continue
            if data.get('started_at') and data.get('finished_at'):
                intervals.append((datetime.fromisoformat(data['started_at']).timestamp(),
                                  datetime.fromisoformat(data['finished_at']).timestamp(), str(path)))
    if not intervals:
        raise RuntimeError('No completed Swarm protocol found')
    return min(i[0] for i in intervals), max(i[1] for i in intervals), [i[2] for i in intervals]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, required=True)
    parser.add_argument('--prometheus-url', default='http://127.0.0.1:9090')
    args = parser.parse_args()
    start, end, sources = report_window(args.results)
    start = math.floor((start - 30) / 5) * 5
    end = min(time.time(), math.ceil(end / 5) * 5)
    folder = args.results / ('metrics_' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ'))
    folder.mkdir()
    index = {'collected_at': utc(), 'start': utc(start), 'end': utc(end), 'step_s': 5,
             'sources': sources, 'format': 'Prometheus query_range JSON, evaluated every 5 s; not original scrape timestamps',
             'queries': {}, 'warnings': [], 'passed': True}
    try:
        probe = get_json(args.prometheus_url, '/api/v1/query', {'query': 'up'})
        if probe.get('status') != 'success':
            raise RuntimeError('Prometheus query API not ready')
    except Exception as error:
        index.update(passed=False, error=type(error).__name__)
        write_json(folder / 'index.json', index)
        seal(folder)
        if (args.results / 'load_report.json').exists():
            seal(args.results)
        print('METRICS INCOMPLETE: ' + str(folder), flush=True)
        return 2
    for name, expression in QUERIES.items():
        try:
            data = get_json(args.prometheus_url, '/api/v1/query_range',
                            {'query': expression, 'start': start, 'end': end, 'step': 5})
            write_json(folder / (name + '.json'), data)
            series = len(data.get('data', {}).get('result', []))
            okay = data.get('status') == 'success' and series > 0
            index['queries'][name] = {'expression': expression, 'series': series, 'passed': okay}
            if not okay:
                index['passed'] = False
                index['warnings'].append(name + ': no usable time series')
        except Exception as error:
            index['passed'] = False
            index['queries'][name] = {'expression': expression, 'error': type(error).__name__}
    try:
        write_json(folder / 'targets_at_export.json', get_json(args.prometheus_url, '/api/v1/targets'))
    except Exception as error:
        index['warnings'].append('targets:' + type(error).__name__)
        index['passed'] = False
    write_json(folder / 'index.json', index)
    seal(folder)
    # Adding metrics changes the directory contents; refresh its outer manifest.
    if (args.results / 'load_report.json').exists():
        seal(args.results)
    print(('METRICS SAVED: ' if index['passed'] else 'METRICS INCOMPLETE: ') + str(folder), flush=True)
    return 0 if index['passed'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
