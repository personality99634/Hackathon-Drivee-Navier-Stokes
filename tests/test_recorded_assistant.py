from concurrent.futures import Future
import csv
from datetime import datetime, timezone
from pathlib import Path
import json
import time

import pytest
from fastapi.testclient import TestClient

from driver_demand.backend.recorded_assistant import RecordedAssistant
from driver_demand.backend.recorded_shift import RecordedShiftError
from driver_demand.backend.ui_commands import UiCommandRouter
from driver_demand.recorded_server import create_recorded_app, select_model, ColdProfitability
from test_recorded_shift import folder, runtime, REAL


class Model:
    manifest = {'model_id': 'fake', 'max_train_ts': '2025-12-01 00:00:00'}
    def __init__(self):
        self.observed = []
    def predict(self, order, context, *, at):
        self.observed.append((order.copy(), context.copy(), at))
        return {'probability': .9, 'profitable': True, 'recommended_bid': order['recommended_price']}


class Speech:
    ready, error = True, None
    def __init__(self, path):
        self.path = path
        self.path.write_bytes(b'RIFFtest')
        self.texts = []
    def submit(self, text):
        self.texts.append(text)
        future = Future()
        future.set_result(self.path)
        return future
    def close(self): pass


class Factory:
    def close(self): pass


@pytest.fixture
def service(folder, tmp_path):
    rt, timer = runtime(folder)
    model = Model()
    svc = RecordedAssistant(rt, model, Speech(tmp_path/'speech.wav'), tmp_path/'logs',
                            router=UiCommandRouter(), wall_ms=lambda: timer.wall().timestamp()*1000)
    svc.start()
    return svc, timer, model


def log_rows(svc):
    with svc.log.path.open(encoding='utf-8', newline='') as stream:
        return list(csv.DictReader(stream))


def begin_trip(svc):
    """Explicit trip setup; shared service fixtures remain on the silent feed."""
    return svc.perform('accept', '001', run_id=svc.runtime.run_id, event_id='primary-trip')


def test_queue_is_not_speech_and_future_never_scored(service):
    svc, timer, model = service
    begin_trip(svc)
    timer.seconds = 4
    svc.tick()
    assert {row[0]['order_id'] for row in model.observed} == {'001', '3'}
    assert log_rows(svc) == []
    queued = svc.poll()['utterances']
    assert len(queued) == 1
    assert len(queued[0]['text'].split()) <= 12
    timer.seconds = 34
    assert svc.poll()['utterances'] == []
    assert log_rows(svc) == []


def test_actual_playback_logged_once_and_never_announce_twice(service):
    svc, timer, model = service
    begin_trip(svc)
    timer.seconds = 4
    svc.tick()
    identity = svc.poll()['utterances'][0]['utterance_id']
    timer.seconds = 4.1
    instant = svc.wall_ms()
    assert svc.speech_ready(identity)['allowed']
    svc.speech_start(identity, instant)
    svc.speech_start(identity, instant)
    svc.speech_finish(identity)
    assert len(log_rows(svc)) == 1
    assert log_rows(svc)[0]['action'] == 'recommend'
    svc.tick()
    assert svc.poll()['utterances'] == []


def test_voice_command_keeps_recording_and_verbatim_speech(service):
    svc, timer, _ = service
    timer.seconds = 1
    svc.capture('speech-1', 'Эй, Драйви, ставь двести рублей!', 'ставь двести рублей', svc.wall_ms())
    state = svc.runtime.snapshot()
    body = {'source': 'voice', 'speech_event_id': 'speech-1', 'text': 'Бери за 999',
            'context': {'run_id': state['run_id'], 'selected_order_id': '001'}}
    result = svc.command(body)
    assert result['text'] == 'Ставлю 200 рублей.'
    assert svc.command(body) == result
    assert len(svc.runtime.actions()) == 1
    assert svc.runtime.snapshot()['feed'] == state['feed']
    row = log_rows(svc)[0]
    assert row['text'] == 'Эй, Драйви, ставь двести рублей!'
    assert row['bid'] == '200' and row['order_id'] == '001'
    assert row['speaker'] == 'driver'


def test_stale_ordinal_never_selects_replacement(service):
    svc, timer, _ = service
    old = svc.runtime.snapshot()
    timer.seconds = 21
    svc.capture('s', 'прими первый заказ', 'прими первый заказ', svc.wall_ms())
    result = svc.command({'speech_event_id': 's', 'context': {'run_id': svc.runtime.run_id,
        'snapshot_id': svc.snapshot_id(old), 'orders': ['001']}})
    assert 'изменилась' in result['text']
    assert svc.runtime.actions() == []


def test_smart_ttl_not_extended_by_speech(service):
    svc, timer, _ = service
    begin_trip(svc)
    timer.seconds = 10
    svc.tick()
    notice = svc.poll()['utterances'][0]
    assert notice['source'] == 'notification'
    svc.speech_start(notice['utterance_id'], svc.wall_ms())
    timer.seconds = 33
    assert svc.reply_context('007', notice['utterance_id'])['remaining_seconds'] == pytest.approx(1)
    timer.seconds = 34
    with pytest.raises(RecordedShiftError):
        svc.reply_context('007', notice['utterance_id'])


def test_api_isolated_no_pause_no_mutation_and_single_driver(folder, tmp_path):
    rt, timer = runtime(folder)
    app = create_recorded_app(folder, runtime=rt, model=Model(), synthesizer=Speech(tmp_path/'a.wav'),
        recognizer_factory=Factory(), admin_key='operator', pairing_code='1234', warmup=False, output=tmp_path/'run')
    with TestClient(app) as client:
        result = client.post('/demo/connect', json={'pairing_code': '1234', 'driver_id': '23357'}).json()
        headers = {'Authorization': 'Bearer '+result['access_token']}
        assert result['session']['mode'] == 'recorded_shift'
        assert result['session']['driver_id'] == '007'
        assert client.post('/recorded/admin/start').status_code == 403
        assert client.post('/recorded/admin/start', headers={'X-Admin-Key': 'operator'}).status_code == 200
        feed = client.get('/demo/orders', headers=headers).json()
        assert [x['order_id'] for x in feed['orders']] == ['001']
        assert client.post('/demo/simulation', headers=headers, json={'speed': 30}).status_code == 409
        assert client.post('/demo/orders/001/accept', headers=headers, json={}).status_code == 409
        assert client.post('/demo/recorded/command', headers=headers,
                           json={'text': 'Бери', 'context': {'run_id': rt.run_id}}).status_code == 409
        assert rt.actions() == []


def test_default_server_replays_beyond_ten_minutes_through_last_csv_row(folder, tmp_path, monkeypatch):
    from driver_demand.backend.recorded_shift import RecordedShiftRuntime
    from test_recorded_shift import Clock, at, rows, write
    timer = Clock()
    feed = rows(folder, 'feed_snapshots')
    feed[-1][2] = at(7200)
    write(folder, 'feed_snapshots', feed)
    notices = rows(folder, 'smart_notifications')
    notices[-1][3] = at(7000)
    write(folder, 'smart_notifications', notices)
    monkeypatch.setattr('driver_demand.recorded_server.RecordedShiftRuntime',
                        lambda recording: RecordedShiftRuntime(recording, clock=timer, wall_clock=timer.wall))
    model = Model()
    app = create_recorded_app(folder, model=model, synthesizer=Speech(tmp_path/'a.wav'),
        recognizer_factory=Factory(), admin_key='operator', pairing_code='1234', warmup=False, output=tmp_path/'run')
    with TestClient(app) as client:
        admin = {'X-Admin-Key': 'operator'}
        prepared = client.get('/recorded/admin/state', headers=admin).json()
        assert prepared['recording']['duration_seconds'] == 7200
        assert prepared['recording']['end_at'] == at(7200)
        token = client.post('/demo/connect', json={'pairing_code': '1234'}).json()['access_token']
        headers = {'Authorization': 'Bearer '+token}
        client.post('/recorded/admin/start', headers=admin).raise_for_status()
        timer.seconds = 601
        state = client.get('/demo/session', headers=headers).json()['recorded_state']
        assert state['status'] == 'running' and state['elapsed_seconds'] == 601
        assert '4' not in {row['order_id'] for row in state['known_orders']}
        timer.seconds = 7200
        state = client.get('/demo/session', headers=headers).json()['recorded_state']
        assert state['status'] == 'finished' and state['elapsed_seconds'] == 7200
        assert state['feed']['ts'] == at(7200)
        feed = client.get('/demo/orders', headers=headers).json()
        assert [row['order_id'] for row in feed['orders']] == ['4']
        assert all(not {'end_at', 'duration_seconds', 'last_event_at'} & context.keys()
                   for _, context, _ in model.observed)


def test_recorded_connection_does_not_require_driver_id_and_serves_apk(folder, tmp_path, monkeypatch):
    apk = tmp_path/'demo.apk'
    apk.write_bytes(b'APK route test')
    monkeypatch.setattr('driver_demand.recorded_server.default_apk_path', lambda root: apk)
    rt, timer = runtime(folder)
    app = create_recorded_app(folder, runtime=rt, model=Model(), synthesizer=Speech(tmp_path/'a.wav'),
        recognizer_factory=Factory(), admin_key='operator', pairing_code='recorded-code', warmup=False, output=tmp_path/'run')
    with TestClient(app) as client:
        for supplied in ({}, {'driver_id': ''}, {'driver_id': '23357'}):
            paired = client.post('/demo/connect', json={'pairing_code': 'recorded-code', **supplied})
            paired.raise_for_status()
            assert paired.json()['driver_id'] == '007'
            assert paired.json()['session']['driver_id'] == '007'
            assert paired.json()['session']['mode'] == 'recorded_shift'
        assert client.post('/demo/connect', json={}).status_code == 401
        assert client.get('/recorded/admin/state').status_code == 403
        settings = client.get('/recorded/admin/state', headers={'X-Admin-Key': 'operator'}).json()['server']
        assert settings['pairing_code'] == 'recorded-code' and settings['apk_present']
        assert settings['folder'] == str(folder.resolve())
        assert 'recorded-code' not in client.get('/').text
        assert '/demo/app.apk' in client.get('/').text
        download = client.get('/demo/app.apk')
        assert download.status_code == 200 and download.content == apk.read_bytes()
        apk.unlink()
        assert client.get('/demo/app.apk').status_code == 404


def test_false_negative_never_mutates(service):
    svc, timer, _ = service
    timer.seconds = 1
    svc.capture('s', 'не бери этот заказ', 'не бери этот заказ', svc.wall_ms())
    svc.command({'speech_event_id': 's', 'context': {'run_id': svc.runtime.run_id, 'selected_order_id': '001'}})
    assert svc.runtime.actions() == []


def test_spoken_late_is_logged_even_if_invalid(service):
    svc, timer, _ = service
    begin_trip(svc)
    timer.seconds = 4
    svc.tick()
    identity = svc.poll()['utterances'][0]['utterance_id']
    timer.seconds = 34.1
    assert not svc.speech_ready(identity)['allowed']
    svc.speech_start(identity, svc.wall_ms())
    svc.speech_finish(identity)
    assert len(log_rows(svc)) == 1


def test_delayed_command_keeps_bid_and_target(service):
    svc, timer, _ = service
    timer.seconds = 1
    svc.capture('delay', 'ставь двести', 'ставь двести', svc.wall_ms())
    timer.seconds = 4
    svc.tick()
    assert log_rows(svc) == []
    svc.command({'speech_event_id': 'delay', 'context': {'run_id': svc.runtime.run_id, 'selected_order_id': '001'}})
    assert log_rows(svc)[0]['bid'] == '200'
    assert log_rows(svc)[0]['order_id'] == '001'


def test_dropped_command_still_logs_spoken_amount(service):
    svc, timer, _ = service
    timer.seconds = 1
    svc.capture('lost', 'ставь двести', 'ставь двести', svc.wall_ms())
    timer.seconds = 17
    svc.tick()
    assert log_rows(svc)[0]['bid'] == '200'
    with pytest.raises(RecordedShiftError):
        svc.command({'speech_event_id': 'lost', 'context': {'run_id': svc.runtime.run_id, 'selected_order_id': '001'}})
    assert svc.runtime.actions() == []


def test_model_cutoff_equality_is_not_past(tmp_path):
    checkpoint = tmp_path/'historical'
    checkpoint.mkdir()
    (checkpoint/'manifest.json').write_text(json.dumps({'max_train_ts': '2025-12-19 00:00:00'}))
    # No model.pt: attempting to load this equal-time model would also fail.
    selected = select_model(tmp_path, '2025-12-19 00:00:00.000')
    assert isinstance(selected, ColdProfitability)
    value = selected.predict({'passenger_price': 200, 'recommended_price': 250}, {}, at='2025-12-18')
    assert value['probability'] is None and not value['profitable']
    assert value['recommended_bid'] == 250


def test_complete_refers_to_accepted_order_after_feed_disappears(service):
    svc, timer, _ = service
    timer.seconds = 1
    svc.command({'source': 'button', 'text': 'Бери', 'event_id': 'a',
                 'context': {'run_id': svc.runtime.run_id, 'selected_order_id': '001'}})
    timer.seconds = 11
    svc.capture('finish', 'заверши поездку', 'заверши поездку', svc.wall_ms())
    result = svc.command({'speech_event_id': 'finish', 'context': {'run_id': svc.runtime.run_id, 'current_order_id': '001'}})
    assert result['order_id'] == '001'
    assert log_rows(svc)[0]['order_id'] == '001'
    assert svc.runtime.snapshot()['feed']['orders'] == []
    assert svc.runtime.actions()[-1]['action'] == 'complete'


def test_decoded_reply_cannot_escape_original_notification_ttl(service):
    svc, timer, _ = service
    begin_trip(svc)
    initial_actions = svc.runtime.actions()
    timer.seconds = 10
    svc.tick()
    identity = svc.poll()['utterances'][0]['utterance_id']
    svc.speech_start(identity, svc.wall_ms())
    timer.seconds = 34.1
    svc.capture('late-reply', 'бери', 'бери', svc.wall_ms(), reply_utterance_id=identity)
    # The same order still exists in the later feed, but its original notice expired.
    with pytest.raises(RecordedShiftError, match='закрыто|заменено'):
        svc.command({'speech_event_id': 'late-reply',
                     'context': {'run_id': svc.runtime.run_id, 'selected_order_id': '3'}})
    assert svc.runtime.actions() == initial_actions
