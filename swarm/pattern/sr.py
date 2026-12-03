import asyncio
import logging
from contextlib import asynccontextmanager
from uuid import UUID
import psycopg
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from .common import Admission, Completion, LabCase, admin_auth, sd_auth, sv_auth, setting
from .ledger import Ledger
ledger = Ledger()

@asynccontextmanager
async def lifespan(app):
    for attempt in range(60):
        try:
            await asyncio.to_thread(ledger.initialize)
            break
        except psycopg.Error:
            if attempt == 59:
                raise RuntimeError('Database startup timeout') from None
            logging.getLogger('uvicorn.error').info('Waiting for accounting database')
            await asyncio.sleep(1)
    with ledger.connect() as c:
        if setting('LAB_MODE', 'false').lower() != 'true':
            c.execute(
                'UPDATE lab_config SET '
                "mode='protected',paused=false"
            )
    yield
app = FastAPI(title='СР - учёт и резервирование', lifespan=lifespan)
from .metrics import instrument, ledger_metrics
metrics = instrument(app, 'sr', lambda: ledger_metrics(ledger))

@app.exception_handler(psycopg.Error)
async def db_error(request, exc):
    return JSONResponse({'reason': 'ledger_unavailable'},
        status_code=503)

@app.get('/health/live')
def live():
    return {'role': 'sr', 'live': True}

@app.get('/health/ready')
def ready():
    with ledger.connect() as c:
        c.execute('SELECT 1')
    return {'ready': True}

@app.post('/internal/admit', dependencies=[Depends(sd_auth)])
def admit(message: Admission):
    code, body = ledger.admit(message.actor, message.request)
    return JSONResponse(body, status_code=code)

@app.get('/internal/requests/{operation_id}',
    dependencies=[Depends(sd_auth)])
def status(operation_id: UUID, actor: str):
    result = ledger.get(operation_id, actor)
    if result is None:
        raise HTTPException(404, 'not_found')
    return result

@app.post('/internal/claim', dependencies=[Depends(sv_auth)])
def claim():
    return {'job': ledger.claim()}

@app.post('/internal/finish', dependencies=[Depends(sv_auth)])
def finish(result: Completion):
    if not ledger.finish(result):
        raise HTTPException(409, 'stale_attempt_or_invalid_result')
    return {'saved': True}

@app.post('/lab/reset', dependencies=[Depends(admin_auth)])
def reset(case: LabCase):
    if (
        case.mode != 'protected' and setting('ALLOW_UNSAFE_BASELINE',
            'false') != 'true'
    ):
        raise HTTPException(403, 'unsafe_baseline_disabled')
    if setting('API_BACKEND', 'model') != 'model':
        raise HTTPException(403, 'model_lab_only')
    ledger.reset_lab(case)
    return {'mode': case.mode, 'paused': case.paused}

@app.post('/lab/worker/{action}', dependencies=[Depends(admin_auth)])
def worker(action: str):
    if action not in ('pause', 'resume'):
        raise HTTPException(422, 'unknown_action')
    with ledger.connect() as c:
        c.execute('UPDATE lab_config SET paused=%s', (action == 'pause',
            ))
    return {'paused': action == 'pause'}

@app.get('/lab/snapshot', dependencies=[Depends(admin_auth)])
def snapshot():
    return ledger.snapshot()
