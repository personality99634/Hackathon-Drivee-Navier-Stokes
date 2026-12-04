"""UI voice phrasing reaches real recorded API targets, not just router labels."""
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from driver_demand.recorded_server import create_recorded_app
from test_recorded_assistant import Model, Speech, Factory
from test_recorded_shift import folder, runtime, write, rows, at


@contextmanager
def api(folder, tmp_path):
    rt, timer = runtime(folder)
    app = create_recorded_app(folder, runtime=rt, model=Model(), synthesizer=Speech(tmp_path/'speech.wav'),
        recognizer_factory=Factory(), admin_key='operator', pairing_code='1234',
        warmup=False, output=tmp_path/'output')
    svc = app.state.recorded
    svc.wall_ms = lambda: timer.wall().timestamp()*1000
    with TestClient(app) as client:
        pair = client.post('/demo/connect', json={'pairing_code': '1234'}).json()
        auth = {'Authorization': 'Bearer '+pair['access_token']}
        client.post('/recorded/admin/start', headers={'X-Admin-Key': 'operator'}).raise_for_status()
        yield client, auth, svc, rt, timer


def voice(client, auth, svc, text, key, context):
    svc.capture(key, 'Эй, Драйви, '+text, text, svc.wall_ms())
    response = client.post('/demo/recorded/command', headers=auth,
        json={'source': 'voice', 'speech_event_id': key, 'context': context})
    response.raise_for_status()
    return response.json()


def test_next_order_voice_synonyms_open_saved_queue_after_source_expiry(folder, tmp_path):
    feeds = rows(folder, 'feed_snapshots')
    feeds.insert(3, ['shift-01', '007', at(35), '2', 15000, '', ''])
    write(folder, 'feed_snapshots', feeds)
    with api(folder, tmp_path) as (client, auth, svc, rt, timer):
        client.post('/demo/orders/001/accept', headers=auth, json={'run_id': rt.run_id}).raise_for_status()
        timer.seconds = 6
        notice = rt.snapshot()['notifications'][0]
        client.post('/demo/orders/3/accept', headers=auth, json={
            'run_id': rt.run_id, 'notification_id': notice['id']}).raise_for_status()
        timer.seconds = 40
        state = rt.snapshot()
        assert not state['notifications'] and not state['feed']['orders']
        saved = svc.trips.snapshot()
        for index, phrase in enumerate(('Открой следующий заказ', 'Покажи следующий заказ',
                'Следующий заказ', 'Нажми на следующий заказ', 'Открой следующий зака')):
            result = voice(client, auth, svc, phrase, f'open-{index}', {
                'run_id': rt.run_id, 'screen': 'trip', 'current_order_id': '001', 'queued_order_id': '3'})
            assert result['status'] == 'ok' and result['ui_action'] == 'open_details'
            assert result['order_id'] == result['order']['order_id'] == '3'
            assert result['order']['status'] == 'queued'
            assert result['trip_snapshot']['queued_order']['order_id'] == '3'
            assert svc.trips.snapshot() == saved and rt.snapshot() == state


@pytest.mark.parametrize('phrase', ['Возьми второй заказ', 'Прими второй заказ', 'Возьми второй закза'])
def test_ordinal_voice_synonyms_keep_frozen_order_across_new_csv_snapshot(folder, tmp_path, phrase):
    feeds = rows(folder, 'feed_snapshots')
    feeds.insert(1, ['shift-01', '007', at(7), '1', 15000, '2;001', '225;115'])
    write(folder, 'feed_snapshots', feeds)
    with api(folder, tmp_path) as (client, auth, svc, rt, timer):
        timer.seconds = 6
        feed = client.get('/demo/orders', headers=auth).json()
        shown = [{'order_id': row['order_id'], 'profitable': row['profitable']} for row in feed['orders']]
        # The live notification is appended as a card; it must not change the
        # frozen second position when the underlying CSV feed later reorders.
        assert [row['order_id'] for row in shown] == ['001', '2', '3']
        timer.seconds = 7
        state = rt.snapshot()
        assert [row['order_id'] for row in state['feed']['orders']] == ['2', '001']
        result = voice(client, auth, svc, phrase, 'take-second', {
            'run_id': rt.run_id, 'screen': 'orders', 'snapshot_id': feed['snapshot_id'], 'orders': shown})
        assert result['status'] == 'accepted' and result['ui_action'] == 'trip'
        assert result['order_id'] == result['trip_snapshot']['order']['order_id'] == '2'
        assert result['session']['active_order_id'] == '2' and rt.snapshot() == state
