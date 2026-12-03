"""Persistent API model. Records configurations; DOES NOT start virtual machines."""
import asyncio
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field
from .common import admin_auth, setting, sv_auth
app = FastAPI(title='MODEL ONLY - заменитель API гипервизора')
from .metrics import instrument
metrics = instrument(app, 'model-api')

@contextmanager
def connect():
    path = Path(setting('MODEL_DB', '.run/model.sqlite3'))
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path, timeout=5)
    c.row_factory = sqlite3.Row
    c.executescript(
        'CREATE TABLE IF NOT EXISTS objects(op TEXT '
        'PRIMARY KEY,body TEXT);\n      CREATE TABLE IF NOT '
        'EXISTS attempts(op TEXT PRIMARY KEY,calls '
        'INTEGER,clean_failure INTEGER);\n      CREATE '
        'TABLE IF NOT EXISTS config(id INTEGER PRIMARY KEY '
        'CHECK(id=1),fault TEXT);\n      INSERT OR IGNORE '
        "INTO config VALUES(1,'none');"
    )
    try:
        with c:
            yield c
    finally:
        c.close()

class ModelVM(BaseModel):
    operation_id: str
    params: dict
    resource: dict

class Fault(BaseModel):
    fault: str = Field(pattern=
        '^(none|timeout_after_create|lookup_unavailable|fai'
        'l_clean|wrong_limits)$'
    )

@app.get('/health/live')
def live():
    return {'live': True, 'backend': 'model', 'real_vms': False}

@app.get('/health/ready')
def ready():
    from fastapi.responses import JSONResponse
    try:
        with connect() as c:
            c.execute('SELECT 1')
        return {'ready': True, 'backend': 'model', 'real_vms': False}
    except (sqlite3.Error, OSError):
        return JSONResponse({'ready': False, 'backend': 'model'}, status_code=503)

@app.post('/vms', dependencies=[Depends(sv_auth)])
async def create(vm: ModelVM):
    with connect() as c:
        fault = c.execute('SELECT fault FROM config').fetchone()[0]
        c.execute(
            'INSERT INTO attempts VALUES(?,1,?) ON '
            'CONFLICT(op) DO UPDATE SET calls=calls+1'
        , (vm.operation_id, int(fault == 'fail_clean')))
        if fault == 'fail_clean':
            raise_after = True
            result = None
        else:
            raise_after = False
            result = {'object_id': 'model-' + vm.operation_id,
                'running': True, 'resource': vm.resource,
                    'operation_id': vm.operation_id, 'backend': 'model'}
            if fault == 'wrong_limits':
                result['resource'] = vm.resource | {'ram_mib': vm.resource['ram_mib'] + 256}
            c.execute('INSERT OR IGNORE INTO objects VALUES(?,?)',
                (vm.operation_id, json.dumps(result)))
            result = json.loads(c.execute('SELECT body FROM objects WHERE op=?', (vm.operation_id,)).fetchone()[0])
    if raise_after:
        raise HTTPException(422, 'confirmed_clean_failure')
    if fault == 'timeout_after_create':
        await asyncio.sleep(1.0)
    if fault == 'lookup_unavailable':
        raise HTTPException(503, 'reply_lost')
    return result

@app.get('/vms/by-request/{operation_id}',
    dependencies=[Depends(sv_auth)])
def lookup(operation_id: str):
    with connect() as c:
        if (
            c.execute('SELECT fault FROM config').fetchone()[0] == 'lookup_unavailable'
        ):
            raise HTTPException(503, 'lookup_unavailable')
        obj = c.execute('SELECT body FROM objects WHERE op=?',
            (operation_id,)).fetchone()
        attempt = c.execute('SELECT * FROM attempts WHERE op=?',
            (operation_id,)).fetchone()
        return {'object': json.loads(obj[0]) if obj else None,
            'definitive_absence': bool(attempt
                and attempt['clean_failure'] and (not obj))}

@app.post('/lab/reset', dependencies=[Depends(admin_auth)])
def reset(fault: Fault):
    with connect() as c:
        c.execute('DELETE FROM objects')
        c.execute('DELETE FROM attempts')
        c.execute('UPDATE config SET fault=?', (fault.fault,))
    return {'backend': 'model', 'real_vms': False}

@app.post('/lab/fault', dependencies=[Depends(admin_auth)])
def fault(fault: Fault):
    with connect() as c:
        c.execute('UPDATE config SET fault=?', (fault.fault,))
    return {'fault': fault.fault}

@app.get('/lab/snapshot', dependencies=[Depends(admin_auth)])
def snapshot():
    with connect() as c:
        return {'backend': 'model', 'real_vms': False,
            'objects': [json.loads(r[0]) for r in c.execute('SELECT body FROM objects ORDER BY op')], 'attempts': [dict(r) for r in c.execute('SELECT * FROM attempts ORDER BY op')]}
