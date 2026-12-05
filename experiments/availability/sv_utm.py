import asyncio
import contextlib
from contextlib import asynccontextmanager
import httpx
from fastapi import FastAPI
from .common import headers, setting
from .resource_logic import same_resources

async def outcome(client, job):
    base = setting('API_URL')
    if not job['reconcile']:
        try:
            r = await client.post(base + '/vms',
                headers=headers('SV_KEY'),
                    json={k: job[k] for k in ('operation_id', 'params',
                        'resource')}, timeout=0.4)
            r.raise_for_status()
            obj = r.json()
            if (
                obj.get('operation_id') == job['operation_id']
                    and obj.get('running') is True
                        and same_resources(obj.get('resource'),
                            job['resource'])
            ):
                return ('completed', obj['object_id'])
            if (
                obj.get('operation_id') == job['operation_id']
                    and (not same_resources(obj.get('resource'),
                        job['resource']))
            ):
                return ('limits_mismatch', None)
        except (httpx.HTTPError, ValueError, KeyError):
            pass
    try:
        r = await client.get(base + '/vms/by-request/' + job['operation_id'], headers=headers('SV_KEY'), timeout=0.4)
        r.raise_for_status()
        body = r.json()
        obj = body.get('object')
        if (
            obj and obj.get('operation_id') == job['operation_id']
                and (obj.get('running') is True)
                    and same_resources(obj.get('resource'),
                        job['resource'])
        ):
            return ('completed', obj['object_id'])
        if (
            obj and obj.get('operation_id') == job['operation_id']
                and (not same_resources(obj.get('resource'),
                    job['resource']))
        ):
            return ('limits_mismatch', None)
        if not obj and body.get('definitive_absence') is True:
            return ('failed_clean', None)
    except (httpx.HTTPError, ValueError, KeyError):
        pass
    return ('unknown', None)

async def run_worker():
    async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
        while True:
            try:
                r = await client.post(setting('SR_URL') + '/internal/claim', headers=headers('SV_KEY'))
                r.raise_for_status()
                job = r.json()['job']
                if job:
                    state, obj = await outcome(client, job)
                    saved = await client.post(setting('SR_URL') + '/internal/finish', headers=headers('SV_KEY'), json={'operation_id': job['operation_id'], 'attempt_id': job['attempt_id'], 'outcome': state, 'object_id': obj})
                    saved.raise_for_status()
                    metrics.attempt(state)
            except (httpx.HTTPError, ValueError, KeyError):
                pass
            await asyncio.sleep(0.05)

@asynccontextmanager
async def lifespan(app):
    if setting('API_BACKEND', 'model') not in ('model', 'utm'):
        raise RuntimeError(
            'Unsupported execution backend'
        )
    task = asyncio.create_task(run_worker())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
app = FastAPI(title='СВ - исполнение операций', lifespan=lifespan)
from .metrics import instrument
metrics = instrument(app, 'sv')

@app.get('/health/live')
def live():
    return {'role': 'sv', 'live': True, 'backend': setting('API_BACKEND', 'model')}

@app.get('/health/ready')
async def ready():
    from fastapi.responses import JSONResponse
    try:
        async with httpx.AsyncClient(timeout=1, trust_env=False) as c:
            sr = await c.get(setting('SR_URL') + '/health/ready')
            api = await c.get(setting('API_URL') + '/health/ready')
            if sr.status_code != 200 or api.status_code != 200:
                raise httpx.ConnectError('not_ready')
        backend = setting('API_BACKEND', 'model')
        data = api.json()
        if backend == 'utm' and (data.get('backend') != 'utm' or data.get('real_vms') is not True):
            return JSONResponse({'ready': False, 'backend': backend}, status_code=503)
        return {'ready': True, 'backend': backend, 'real_vms': backend == 'utm'}
    except (httpx.HTTPError, ValueError):
        return JSONResponse({'ready': False}, status_code=503)
