import json
from uuid import UUID
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from .common import VMRequest, headers, principal, setting
app = FastAPI(title='СД - допуск клиентских запросов')
from .metrics import instrument
metrics = instrument(app, 'sd')

async def forward(method, path, **kwargs):
    try:
        async with httpx.AsyncClient(timeout=12,
            trust_env=False) as client:
            r = await client.request(method, setting('SR_URL') + path,
                headers=headers('SD_KEY'), **kwargs)
        return JSONResponse(r.json(), status_code=r.status_code)
    except (httpx.HTTPError, ValueError):
        return JSONResponse({'reason': 'reservation_service_unavailable'}, status_code=503)

@app.get('/health/live')
def live():
    return {'role': 'sd', 'live': True}

@app.get('/health/ready')
async def ready():
    return await forward('GET', '/health/ready')

@app.post('/api/v1/vm-requests')
async def create(request: Request):
    who = principal(request.headers.get('authorization'))
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 65536:
            raise HTTPException(413, 'body_too_large')
    try:
        data = VMRequest.model_validate(json.loads(raw))
    except (ValidationError, ValueError, UnicodeError):
        raise HTTPException(422, 'invalid_request')
    if data.project_id not in who['projects']:
        raise HTTPException(403, 'project_forbidden')
    if (
        data.template_id != 'base-vm'
            or data.cpu_limit_mcpu > data.vcpu_count * 1000
    ):
        raise HTTPException(422, 'invalid_configuration')
    return await forward('POST', '/internal/admit',
        json={'actor': who['actor'],
            'request': data.model_dump(mode='json')})

@app.get('/api/v1/vm-requests/{operation_id}')
async def status(operation_id: UUID, request: Request):
    who = principal(request.headers.get('authorization'))
    return await forward('GET', f'/internal/requests/{operation_id}',
        params={'actor': who['actor']})
