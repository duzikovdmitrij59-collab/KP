import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pattern.metrics import Registry, instrument


def test_histogram_is_cumulative_and_thread_safe():
    registry = Registry('test')
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: registry.observe('POST', '/requests/{id}', 202, .02), range(1000)))
    text = '\n'.join(registry.render())
    assert 'le="0.01"} 0' in text
    assert 'le="0.025"} 1000' in text
    assert 'le="+Inf"} 1000' in text
    assert 'status="202"} 1000' in text


def test_metrics_use_route_templates_and_exclude_scrapes():
    app = FastAPI()
    instrument(app, 'test')

    @app.get('/requests/{request_id}')
    def request(request_id: str):
        return {'id': request_id}

    client = TestClient(app)
    client.get('/requests/private-id-one')
    client.get('/requests/private-id-two')
    client.get('/not-a-route/private-id-three')
    first = client.get('/metrics').text
    assert '/requests/{request_id}' in first
    assert 'private-id' not in first
    assert 'route="unmatched"' in first
    assert 'status="404"' in first
    assert client.get('/metrics').text == first


def test_scraping_ledger_does_not_change_accounting(lab):
    lab.reset()
    before = lab.snapshot()
    response = lab.call('SR', 'GET', '/metrics', key=None)
    assert response.status_code == 200
    assert 'pattern_ledger_up 1' in response.text
    assert 'pattern_budget_value{scope="server",kind="limits",resource="vm_count"} 3' in response.text
    assert lab.snapshot()['budgets'] == before['budgets']
    assert lab.snapshot()['requests'] == before['requests']


def test_parallel_schema_start_preserves_existing_accounting(lab, monkeypatch):
    from pattern.ledger import Ledger
    monkeypatch.setenv('DATABASE_URL', lab.cfg['DATABASE_URL'])
    lab.reset()
    before = lab.snapshot()['budgets']
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: Ledger().initialize(), range(4)))
    assert lab.snapshot()['budgets'] == before


def test_all_services_expose_metrics_and_model_readiness(lab):
    for role in ('SD', 'SR', 'SV', 'API'):
        response = lab.call(role, 'GET', '/metrics', key=None)
        assert response.status_code == 200
        assert 'pattern_service_info{' in response.text
    response = lab.call('API', 'GET', '/health/ready', key=None)
    assert response.status_code == 200
    assert response.json()['real_vms'] is False
