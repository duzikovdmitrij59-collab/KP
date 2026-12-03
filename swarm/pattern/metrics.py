"""Small Prometheus text exporter. Quota decisions stay in resource_logic.py."""
import logging
import os
import threading
import time
from collections import defaultdict

from fastapi.responses import Response

BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)
LOG = logging.getLogger('uvicorn.error')


def labels(values):
    def escape(value):
        return str(value).replace('\\', '\\\\').replace('\n', '\\n').replace('"', '\\"')
    return '{' + ','.join(f'{k}="{escape(v)}"' for k, v in values.items()) + '}'


class Registry:
    def __init__(self, service):
        self.service = service
        self.lock = threading.Lock()
        self.requests = {}
        self.attempts = defaultdict(int)

    def observe(self, method, route, status, duration):
        key = (method, route, str(status))
        with self.lock:
            item = self.requests.setdefault(key, [0, 0.0, [0] * len(BUCKETS)])
            item[0] += 1
            item[1] += duration
            for i, bound in enumerate(BUCKETS):
                if duration <= bound:
                    item[2][i] += 1

    def attempt(self, outcome):
        with self.lock:
            self.attempts[outcome] += 1

    def render(self):
        lines = [
            '# HELP pattern_service_info Service and container identity.',
            '# TYPE pattern_service_info gauge',
            'pattern_service_info' + labels({'service': self.service,
                'replica': os.environ.get('HOSTNAME', 'local')}) + ' 1',
            '# HELP pattern_http_requests_total Completed HTTP requests, excluding health and metrics.',
            '# TYPE pattern_http_requests_total counter',
            '# HELP pattern_http_request_duration_seconds Full HTTP response duration.',
            '# TYPE pattern_http_request_duration_seconds histogram',
            '# HELP pattern_worker_attempts_total Worker attempts acknowledged by the ledger.',
            '# TYPE pattern_worker_attempts_total counter',
        ]
        with self.lock:
            for (method, route, status), (count, total, buckets) in self.requests.items():
                base = {'service': self.service, 'method': method,
                    'route': route, 'status': status}
                lines.append('pattern_http_requests_total' + labels(base) + f' {count}')
                for bound, n in zip(BUCKETS, buckets):
                    lines.append('pattern_http_request_duration_seconds_bucket' +
                        labels(base | {'le': str(bound)}) + f' {n}')
                lines.append('pattern_http_request_duration_seconds_bucket' +
                    labels(base | {'le': '+Inf'}) + f' {count}')
                lines.append('pattern_http_request_duration_seconds_sum' + labels(base) + f' {total}')
                lines.append('pattern_http_request_duration_seconds_count' + labels(base) + f' {count}')
            for outcome, count in self.attempts.items():
                lines.append('pattern_worker_attempts_total' +
                    labels({'service': self.service, 'outcome': outcome}) + f' {count}')
        return lines


class HTTPMetrics:
    def __init__(self, app, registry):
        self.app = app
        self.registry = registry

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['path'] == '/metrics' or scope['path'].startswith('/health/'):
            return await self.app(scope, receive, send)
        started = time.perf_counter()
        status = 500

        async def wrapped(message):
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
            await send(message)

        try:
            await self.app(scope, receive, wrapped)
        finally:
            # Route templates prevent request IDs from creating unbounded label sets.
            route = getattr(scope.get('route'), 'path', 'unmatched')
            method = scope['method']
            if method not in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'):
                method = 'OTHER'
            duration = time.perf_counter() - started
            self.registry.observe(method, route, status, duration)
            if route in ('/api/v1/vm-requests', '/internal/admit'):
                LOG.info('service=%s method=%s route=%s status=%s duration_ms=%.3f',
                    self.registry.service, method, route, status, duration * 1000)


def instrument(app, service, extra=None):
    registry = Registry(service)
    app.add_middleware(HTTPMetrics, registry=registry)

    @app.get('/metrics', include_in_schema=False)
    def metrics():
        lines = registry.render()
        if extra:
            lines.extend(extra())
        return Response('\n'.join(lines) + '\n',
            media_type='text/plain; version=0.0.4; charset=utf-8')

    return registry


def ledger_metrics(ledger):
    """Database-wide gauges; take max across SR replicas, never sum them."""
    lines = [
        '# HELP pattern_ledger_up Whether the accounting database could be read.',
        '# TYPE pattern_ledger_up gauge',
        '# HELP pattern_budget_value Database-wide budget; deduplicate SR replicas with max.',
        '# TYPE pattern_budget_value gauge',
        '# HELP pattern_requests_in_state Database-wide request count by state.',
        '# TYPE pattern_requests_in_state gauge',
        '# HELP pattern_completed_duration_seconds_average Mean admission-to-completion duration of retained completed operations.',
        '# TYPE pattern_completed_duration_seconds_average gauge',
        '# HELP pattern_oldest_pending_seconds Age of the oldest non-terminal operation.',
        '# TYPE pattern_oldest_pending_seconds gauge',
    ]
    try:
        with ledger.connect() as c:
            c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            budgets = c.execute('SELECT * FROM budgets ORDER BY scope').fetchall()
            states = c.execute('SELECT state,count(*) AS n FROM requests GROUP BY state').fetchall()
            duration = c.execute("SELECT COALESCE(avg(extract(epoch FROM updated_at-created_at)),0) AS seconds FROM requests WHERE state='completed'").fetchone()['seconds']
            age = c.execute("SELECT COALESCE(max(extract(epoch FROM clock_timestamp()-created_at)),0) AS seconds FROM requests WHERE state IN ('admitted','executing','unknown')").fetchone()['seconds']
        lines.append('pattern_ledger_up 1')
        for budget in budgets:
            for kind in ('limits', 'allocated', 'reserved'):
                for resource, value in budget[kind].items():
                    lines.append('pattern_budget_value' + labels({'scope': budget['scope'],
                        'kind': kind, 'resource': resource}) + f' {value}')
        counts = {row['state']: row['n'] for row in states}
        for state in ('admitted', 'executing', 'unknown', 'completed', 'rejected', 'failed'):
            lines.append('pattern_requests_in_state' + labels({'state': state}) + f' {counts.get(state, 0)}')
        lines.append(f'pattern_completed_duration_seconds_average {float(duration)}')
        lines.append(f'pattern_oldest_pending_seconds {float(age)}')
    except Exception:
        lines.append('pattern_ledger_up 0')
    return lines
