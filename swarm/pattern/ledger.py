import time
from pathlib import Path
from uuid import uuid4
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from .common import GiB, ZERO, setting
from .resource_logic import all_budgets_fit, budgets_available, change_resources, count_only_fits

class Ledger:

    def connect(self):
        return psycopg.connect(setting('DATABASE_URL'),
            row_factory=dict_row, connect_timeout=2,
                options='-c statement_timeout=10000 -c lock_timeout=8000')

    def initialize(self):
        with self.connect() as c:
            # Serialize schema initialization when several SR replicas start together.
            c.execute('SELECT pg_advisory_xact_lock(7340001)')
            c.execute(Path(__file__).with_name('schema.sql').read_text())
            limit = dict(vm_count=3, disk_bytes=40 * GiB, ram_mib=1536,
                cpu_mcpu=3000)
            for scope in ('server', 'project:coursework'):
                c.execute(
                    'INSERT INTO budgets VALUES (%s,%s,%s,%s) ON '
                    'CONFLICT DO NOTHING'
                , (scope, Jsonb(limit), Jsonb(ZERO), Jsonb(ZERO)))

    def lock_budgets(self, c, project):
        return [c.execute('SELECT * FROM budgets WHERE scope=%s FOR UPDATE', (s,)).fetchone() for s in ('server', 'project:' + project)]

    @staticmethod
    def event(c, op, state, details):
        c.execute(
            'INSERT INTO events(operation_id,state,details) '
            'VALUES(%s,%s,%s)'
        , (op, state, details))

    @staticmethod
    def change(c, budgets, resource, source=None, target=None):
        for b in budgets:
            for field, sign in ((source, -1), (target, 1)):
                if field:
                    b[field] = change_resources(b[field], resource,
                        sign)
            c.execute(
                'UPDATE budgets SET allocated=%s,reserved=%s WHERE '
                'scope=%s'
            , (Jsonb(b['allocated']), Jsonb(b['reserved']), b['scope']))

    def admit(self, actor, request):
        with self.connect() as c:
            cfg = c.execute('SELECT * FROM lab_config').fetchone()
            stale_ok = None
            if cfg['mode'] == 'racy_count':
                before = c.execute("SELECT * FROM budgets WHERE scope='server'").fetchone()
                stale_ok = before['allocated']['vm_count'] < before['limits']['vm_count']
                time.sleep(0.12)
            budgets = self.lock_budgets(c, request.project_id)
            if not budgets_available(budgets):
                return (403, {'reason': 'unknown_project'})
            prior = c.execute(
                'SELECT * FROM requests WHERE actor=%s AND '
                'project=%s AND client_key=%s'
            , (actor, request.project_id,
                request.request_id)).fetchone()
            if prior:
                if prior['fingerprint'] != request.fingerprint():
                    return (409, {'reason': 'idempotency_conflict',
                        'operation_id': str(prior['id'])})
                return (409 if prior['state'] == 'rejected' else 202,
                    self.public(prior))
            cfg = c.execute('SELECT * FROM lab_config').fetchone()
            if cfg['blocked']:
                return (503,
                    {'reason': 'platform_limits_require_reconciliation'})
            count = c.execute(
                'SELECT count(*) AS n FROM requests WHERE actor=%s '
                "AND created_at > clock_timestamp()-interval '1 "
                "minute'"
            , (actor,)).fetchone()['n']
            if count >= cfg['rate_limit']:
                return (429, {'reason': 'rate_limit'})
            resource = request.resource()
            if cfg['mode'] == 'protected':
                allowed = all_budgets_fit(budgets, resource)
            elif cfg['mode'] == 'count_only':
                allowed = count_only_fits(budgets)
            else:
                allowed = stale_ok
            state, held, reason = ('admitted', 'reserved',
                None) if allowed else ('rejected', 'none',
                    'quota_exceeded')
            op = uuid4()
            row = c.execute(
                'INSERT INTO requests(id,actor,project,client_key,f'
                'ingerprint,params,resource,state,held,reason)\n    '
                '            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) '
                'RETURNING *'
            , (op, actor, request.project_id, request.request_id,
                request.fingerprint(), Jsonb(request.parameters()),
                    Jsonb(resource), state, held, reason)).fetchone()
            if allowed:
                self.change(c, budgets, resource, target='reserved')
            self.event(c, op, state, reason or 'budget_reserved')
            return (202 if allowed else 409, self.public(row))

    @staticmethod
    def public(row):
        return {k: str(row[k]) if row[k] is not None and k in ('id',
            'client_key') else row[k] for k in ('id', 'client_key',
                'state', 'reason',
                    'object_id')} | {'operation_id': str(row['id'])}

    def get(self, op, actor):
        with self.connect() as c:
            row = c.execute('SELECT * FROM requests WHERE id=%s AND actor=%s', (op, actor)).fetchone()
            return self.public(row) if row else None

    def claim(self):
        with self.connect() as c:
            if (
                c.execute('SELECT paused FROM lab_config').fetchone()['paused']
            ):
                return None
            row = c.execute(
                'SELECT * FROM requests\n                WHERE '
                "state='admitted' OR (state IN "
                "('executing','unknown') AND "
                'lease_until<clock_timestamp())\n                '
                'ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1'
            ).fetchone()
            if not row:
                return None
            reconcile = row['state'] != 'admitted'
            attempt = uuid4()
            c.execute(
                'UPDATE requests SET '
                "state='executing',attempt_id=%s,lease_until=clock_"
                "timestamp()+interval '3 "
                "seconds',updated_at=clock_timestamp() WHERE id=%s"
            , (attempt, row['id']))
            self.event(c, row['id'], 'executing',
                'reconcile' if reconcile else 'first_attempt')
            return {'operation_id': str(row['id']),
                'attempt_id': str(attempt), 'params': row['params'],
                    'resource': row['resource'], 'reconcile': reconcile}

    def finish(self, result):
        with self.connect() as c:
            first = c.execute('SELECT project FROM requests WHERE id=%s', (result.operation_id,)).fetchone()
            if not first:
                return False
            budgets = self.lock_budgets(c, first['project'])
            row = c.execute('SELECT * FROM requests WHERE id=%s FOR UPDATE', (result.operation_id,)).fetchone()
            if str(row['attempt_id']) != str(result.attempt_id):
                return False
            if row['held'] != 'reserved':
                return row['state'] in ('completed', 'failed')
            if result.outcome == 'completed':
                if not result.object_id:
                    return False
                self.change(c, budgets, row['resource'],
                    source='reserved', target='allocated')
                state, held = ('completed', 'allocated')
            elif result.outcome == 'failed_clean':
                self.change(c, budgets, row['resource'],
                    source='reserved')
                state, held = ('failed', 'none')
            else:
                state, held = ('unknown', 'reserved')
                if result.outcome == 'limits_mismatch':
                    c.execute('UPDATE lab_config SET blocked=true')
            c.execute(
                'UPDATE requests SET '
                'state=%s,held=%s,object_id=%s,lease_until=clock_ti'
                "mestamp()+interval '1 "
                "second',updated_at=clock_timestamp() WHERE id=%s"
            , (state, held, result.object_id, result.operation_id))
            self.event(c, result.operation_id, state, result.outcome)
            return True

    def reset_lab(self, case):
        with self.connect() as c:
            c.execute('TRUNCATE events,requests RESTART IDENTITY')
            for scope, limit in (('server', case.limit),
                ('project:coursework', case.project_limit
                    or case.limit)):
                c.execute(
                    'UPDATE budgets SET '
                    'limits=%s,allocated=%s,reserved=%s WHERE scope=%s'
                , (Jsonb(limit.model_dump()), Jsonb(ZERO), Jsonb(ZERO),
                    scope))
            c.execute(
                'UPDATE lab_config SET '
                'mode=%s,paused=%s,rate_limit=%s,blocked=false'
            , (case.mode, case.paused, case.rate_limit))

    def snapshot(self):
        with self.connect() as c:
            c.execute(
                'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, '
                'READ ONLY'
            )
            budgets = c.execute('SELECT * FROM budgets ORDER BY scope').fetchall()
            rows = c.execute(
                'SELECT id,actor,state,held,resource,object_id '
                'FROM requests ORDER BY created_at'
            ).fetchall()
            events = c.execute('SELECT * FROM events ORDER BY seq').fetchall()
            return {'postgres_version': c.execute('SHOW server_version').fetchone()['server_version'], 'budgets': budgets, 'requests': rows, 'events': events, 'config': c.execute('SELECT * FROM lab_config').fetchone()}
