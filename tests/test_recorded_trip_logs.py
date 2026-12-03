"""Trip diagnostics ownership, timing and persistence without a live recording."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

from fastapi.testclient import TestClient
from fastapi import HTTPException
import pytest

from driver_demand.backend.recorded_trip_logs import RecordedTripLogs
from driver_demand.backend.trip_logs import ClientTripEvent
from driver_demand.recorded_server import create_recorded_app
from test_recorded_assistant import Model, Speech, Factory, service
from test_recorded_shift import folder, runtime


def event(identity='client-1', trace='trace-1', order='001', **extra):
    return {'event_id': identity, 'trace_id': trace, 'run_id': 'test-run', 'order_id': order,
            'operation': 'voice_command', 'stage': 'request_started', 'elapsed_ms': 1.25, **extra}


@pytest.fixture
def api(folder, tmp_path):
    rt, timer = runtime(folder)
    app = create_recorded_app(folder, runtime=rt, model=Model(), synthesizer=Speech(tmp_path/'a.wav'),
        recognizer_factory=Factory(), admin_key='operator', pairing_code='1234', warmup=False, output=tmp_path/'run')
    with TestClient(app) as client:
        auth = client.post('/demo/connect', json={'pairing_code': '1234'}).json()
        headers = {'Authorization': 'Bearer '+auth['access_token']}
        admin = {'X-Admin-Key': 'operator'}
        client.post('/recorded/admin/start', headers=admin).raise_for_status()
        yield client, headers, admin, app, rt, timer


def recorded_command(api, *, order=None, trace='trace-1'):
    client, headers, _, _, rt, _ = api
    feed = client.get('/demo/orders', headers=headers).json()
    # Resolve a voice ordinal with no header target, exactly as Android does.
    context = {'run_id': rt.run_id, 'screen': 'orders', 'snapshot_id': feed['snapshot_id'],
               'orders': [{'order_id': o['order_id'], 'profitable': o['profitable']} for o in feed['orders']]}
    supplied = {**headers, 'X-Trace-Id': trace, 'X-Simulation-Run-Id': rt.run_id}
    if order:
        supplied['X-Trip-Order-Id'] = order
    response = client.post('/demo/recorded/command', headers=supplied,
        json={'source': 'button', 'text': 'Прими первый заказ', 'event_id': 'accept-1', 'context': context})
    response.raise_for_status()
    return response.json()


def test_unknown_voice_target_binds_to_resolved_order_and_keeps_early_timing(api, tmp_path):
    client, headers, admin, app, rt, _ = api
    result = recorded_command(api)
    assert result['status'] == 'accepted' and result['order_id'] == '001'
    response = client.post('/demo/telemetry', headers=headers, json={'events': [
        event(), event('client-2', stage='trip_screen_ready', elapsed_ms=145.2)]})
    assert response.json()['accepted'] == 2
    report = client.get('/recorded/admin/trips/001?run_id=test-run', headers=admin).json()
    server = [e for e in report['events'] if e['source'] == 'server']
    assert [e['stage'] for e in server] == ['http_received', 'command_resolved', 'action_applied', 'http_response_ready']
    assert 0 <= server[0]['elapsed_ms'] <= server[1]['elapsed_ms'] <= server[2]['elapsed_ms'] <= server[3]['elapsed_ms']
    assert server[-1]['status_code'] == 200 and server[-1]['duration_ms'] > 0
    assert report['summary']['client_events'] == 2
    assert report['trip']['order_id'] == '001' and report['trip']['driver_id'] == '007'
    assert app.state.recorded_trip_logs.path(rt.run_id) == tmp_path/'run'/'test-run'/'trip-logs.sqlite3'
    assert client.get('/recorded/admin/trips?run_id=test-run', headers=admin).json()['trips'][0]['order_id'] == '001'


def test_header_cannot_bind_command_to_another_or_unobserved_order(api):
    client, headers, _, _, _, _ = api
    assert recorded_command(api, order='5')['order_id'] == '001'
    assert client.post('/demo/telemetry', headers=headers, json={'events': [event(order='5')]}).status_code == 403
    assert client.post('/demo/telemetry', headers=headers, json={'events': [event()]}).json()['accepted'] == 1


def test_telemetry_rejects_unknown_trace_wrong_run_and_invalid_payloads_atomically(api):
    client, headers, _, _, _, _ = api
    recorded_command(api)
    batch = [event(), event('unknown', trace='unknown')]
    assert client.post('/demo/telemetry', headers=headers, json={'events': batch}).status_code == 403
    assert client.post('/demo/telemetry', headers=headers, json={'events': [event()]}).json()['accepted'] == 1
    assert client.post('/demo/telemetry', headers=headers, json={'events': [event(run_id='old-run')]}).status_code == 409
    for bad in [event(order=''), event(operation='delete'), event(elapsed_ms=-1), event(raw_audio='secret')]:
        assert client.post('/demo/telemetry', headers=headers, json={'events': [bad]}).status_code == 422


def test_detail_drops_free_form_text_and_is_admin_only(api):
    client, headers, admin, _, _, _ = api
    recorded_command(api)
    secret = 'Authorization Bearer private-token; passenger said accept first order'
    client.post('/demo/telemetry', headers=headers, json={'events': [event(detail=secret)]}).raise_for_status()
    report = client.get('/recorded/admin/trips/001?run_id=test-run', headers=admin)
    assert secret not in report.text and all(e['detail'] == '' for e in report.json()['events'])
    assert client.get('/recorded/admin/trips/001?run_id=test-run', headers=headers).status_code == 403
    assert client.get('/recorded/admin/trips/001?run_id=old-run', headers=admin).status_code == 409
    assert client.get('/recorded/admin/trips/5?run_id=test-run', headers=admin).status_code == 404


def test_duplicate_events_are_idempotent_and_large_telemetry_is_bounded(api):
    client, headers, _, _, _, _ = api
    recorded_command(api)
    response = client.post('/demo/telemetry', headers=headers, json={'events': [event(), event()]})
    assert response.json()['accepted'] == 1 and response.json()['duplicates'] == 1
    assert client.post('/demo/telemetry', headers=headers, json={'events': [event()]}).json()['duplicates'] == 1
    assert client.post('/demo/telemetry', headers=headers, json={'events': [event()] * 65}).status_code == 422
    assert client.post('/demo/telemetry', headers=headers, content=b'x' * 65537).status_code == 413


def test_completion_trace_stays_with_completed_order_and_failed_request_is_visible(api):
    client, headers, admin, _, rt, _ = api
    recorded_command(api)
    trace = {**headers, 'X-Trace-Id': 'complete-1', 'X-Simulation-Run-Id': rt.run_id}
    client.post('/demo/orders/001/complete', headers=trace, json={'run_id': rt.run_id, 'event_id': 'done'}).raise_for_status()
    client.post('/demo/orders/001/complete', headers={**trace, 'X-Trace-Id': 'failed-1'},
                json={'run_id': rt.run_id, 'event_id': 'done-again'})
    report = client.get('/recorded/admin/trips/001?run_id=test-run', headers=admin).json()
    assert report['trip']['status'] == 'completed' and report['trip']['completed_at']
    assert any(e['trace_id'] == 'failed-1' and e['status_code'] == 409 for e in report['events'])


def test_storage_failure_does_not_turn_accepted_trip_into_error(api, monkeypatch):
    _, _, _, app, _, _ = api
    def broken(_):
        raise sqlite3.OperationalError('private path detail must not be logged')
    monkeypatch.setattr(app.state.recorded_trip_logs, '_connect', broken)
    assert recorded_command(api)['status'] == 'accepted'


def test_quota_is_atomic_across_concurrent_uploads_and_driver_is_checked(service, tmp_path):
    svc, _, _ = service
    logs = RecordedTripLogs(svc, tmp_path/'logs', max_client_per_order=1)
    trace = logs.begin('007', 'trace-1', 'accept')
    logs.record(trace, 'http_received')
    assert logs.bind(trace, '001')
    def submit(identity):
        try:
            return logs.ingest('007', [ClientTripEvent(**event(identity))])['accepted']
        except HTTPException as error:
            return error.status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, ['a', 'b'])) == [1, 429]
    with pytest.raises(HTTPException) as error:
        logs.ingest('008', [ClientTripEvent(**event('other'))])
    assert error.value.status_code == 409
    reopened = RecordedTripLogs(svc, tmp_path/'logs')
    assert reopened.report('001', 'test-run')['summary']['client_events'] == 1


def test_global_budget_bounds_server_and_client_events(service, tmp_path):
    svc, _, _ = service
    logs = RecordedTripLogs(svc, tmp_path/'logs', max_events_per_run=2)
    trace = logs.begin('007', 'trace-1', 'accept')
    logs.record(trace, 'http_received')
    assert logs.bind(trace, '001')
    for _ in range(10):
        logs.record(trace, 'command_resolved')
    assert len(logs.report('001', 'test-run')['events']) == 2
    with pytest.raises(HTTPException) as error:
        logs.ingest('007', [ClientTripEvent(**event())])
    assert error.value.status_code == 429
