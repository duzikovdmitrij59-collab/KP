import hashlib
import hmac
import json
import os
from pathlib import Path
from typing import Annotated
from uuid import UUID
from fastapi import Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from .resource_logic import NAMES, fits, zero_resources
ZERO = zero_resources()
GiB = 1024 ** 3
IntPositive = Annotated[int, Field(strict=True, gt=0)]

def setting(name, default=None):
    filename = os.environ.get(name + '_FILE')
    return Path(filename).read_text().strip() if filename else os.environ.get(name, default)

def secret(name):
    value = setting(name)
    if not value or len(value) < 24:
        raise RuntimeError(f'Missing or short secret: {name}')
    return value

def authorize(value, name):
    if (
        not value or not hmac.compare_digest(value,
            'Bearer ' + secret(name))
    ):
        raise HTTPException(401, 'invalid_credentials')

def sd_auth(authorization: str | None=Header(None)):
    authorize(authorization, 'SD_KEY')

def sv_auth(authorization: str | None=Header(None)):
    authorize(authorization, 'SV_KEY')

def admin_auth(authorization: str | None=Header(None)):
    if setting('LAB_MODE', 'false').lower() != 'true':
        raise HTTPException(404, 'not_found')
    authorize(authorization, 'ADMIN_KEY')

def principal(authorization: str | None):
    for key, name in (('USER_KEY', 'user'), ('ATTACKER_KEY',
        'adversary')):
        if (
            authorization and hmac.compare_digest(authorization,
                'Bearer ' + secret(key))
        ):
            return {'actor': name, 'projects': ['coursework']}
    raise HTTPException(401, 'invalid_credentials')

def headers(key):
    return {'Authorization': 'Bearer ' + secret(key)}

class VMRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_id: UUID
    project_id: str = Field(pattern='^[a-zA-Z0-9_-]{1,48}$')
    template_id: str = Field(pattern='^[a-zA-Z0-9_-]{1,48}$')
    vcpu_count: IntPositive = Field(le=16)
    cpu_limit_mcpu: IntPositive = Field(le=16000)
    ram_mib: IntPositive = Field(le=65536)
    disk_max_gib: IntPositive = Field(le=1024)

    def parameters(self):
        return self.model_dump(mode='json', exclude={'request_id'})

    def resource(self):
        return {'vm_count': 1, 'disk_bytes': self.disk_max_gib * GiB,
            'ram_mib': self.ram_mib, 'cpu_mcpu': self.cpu_limit_mcpu}

    def fingerprint(self):
        return hashlib.sha256(json.dumps(self.parameters(),
            sort_keys=True).encode()).hexdigest()

class Admission(BaseModel):
    actor: str = Field(pattern='^[a-zA-Z0-9_-]{1,48}$')
    request: VMRequest

class Completion(BaseModel):
    operation_id: UUID
    attempt_id: UUID
    outcome: str = Field(pattern='^(completed|unknown|failed_clean|limits_mismatch)$')
    object_id: str | None = None

class BudgetConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')
    vm_count: IntPositive = Field(le=10000)
    disk_bytes: IntPositive
    ram_mib: IntPositive
    cpu_mcpu: IntPositive

class LabCase(BaseModel):
    limit: BudgetConfig
    project_limit: BudgetConfig | None = None
    mode: str = Field(default='protected',
        pattern='^(protected|count_only|racy_count)$')
    paused: bool = True
    rate_limit: int = Field(default=1000, ge=1, le=100000)
