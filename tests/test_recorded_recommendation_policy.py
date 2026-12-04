"""Recommendation policy changes presentation, never the recorded city events."""

from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from driver_demand.backend.recorded_assistant import RecordedAssistant
from driver_demand.backend.recorded_shift import RecordedShiftError
from driver_demand.backend.ui_commands import UiCommandRouter
from driver_demand.recorded_server import create_recorded_app
from test_recorded_assistant import Model, Speech, Factory, begin_trip, log_rows, service
from test_recorded_shift import folder, runtime, at, rows, write


class SelectiveModel(Model):
    def __init__(self, profitable=()):
        super().__init__()
        self.profitable = set(profitable)

    def predict(self, order, context, *, at):
        value = super().predict(order, context, at=at)
        accepted = order['order_id'] in self.profitable
        return {**value, 'profitable': accepted, 'probability': .9 if accepted else .1}


def build_service(folder, tmp_path, profitable=()):
    rt, timer = runtime(folder)
    model = SelectiveModel(profitable)
    svc = RecordedAssistant(rt, model, Speech(tmp_path/'policy.wav'), tmp_path/'logs',
                            router=UiCommandRouter(), wall_ms=lambda: timer.wall().timestamp()*1000)
    svc.start()
    return svc, timer, model


def source_bytes(folder):
    return {path.name: path.read_bytes() for path in folder.glob('*.csv')}


def stable_context(svc, notice):
    return f"notification:{svc.runtime.run_id}:{notice['id']}"


def test_profitable_smart_says_explicit_recommendation_and_logs_only_actual_speech(service):
    svc, timer, _ = service
    begin_trip(svc)
    timer.seconds = 4
    svc.tick()
    offered = svc.smart_offer()
    queued = svc.poll()['utterances']
    assert len(queued) == 1 and queued[0]['source'] == 'notification'
    assert queued[0]['action'] == 'recommend'
    assert queued[0]['text'].startswith('Выгодный заказ')
    assert len(queued[0]['text'].split()) <= 12
    assert offered['utterance_id'] == queued[0]['utterance_id']
    assert offered['reply_context_id'] == stable_context(svc, svc.runtime.snapshot()['notifications'][0])
    assert log_rows(svc) == []
    svc.speech_start(queued[0]['utterance_id'], svc.wall_ms())
    assert log_rows(svc) == []
    svc.speech_finish(queued[0]['utterance_id'])
    assert [(row['order_id'], row['action'], row['text']) for row in log_rows(svc)] == [
        ('3', 'recommend', queued[0]['text'])]


def test_unprofitable_nearby_smart_is_announced_without_profitable_claim_or_fictional_log(folder, tmp_path):
    original = source_bytes(folder)
    svc, timer, _ = build_service(folder, tmp_path)
    begin_trip(svc)
    timer.seconds = 4
    svc.tick()
    state = svc.runtime.snapshot()
    offer = svc.smart_offer()
    assert [notice['order_id'] for notice in state['notifications']] == ['3']
    assert offer['order']['order_id'] == '3' and offer['order']['profitable'] is False
    queued = svc.poll()['utterances']
    assert len(queued) == 1 and queued[0]['action'] == 'announce'
    assert not queued[0]['text'].startswith('Выгодный заказ')
    assert len(queued[0]['text'].split()) <= 12
    assert log_rows(svc) == []
    context_id = stable_context(svc, state['notifications'][0])
    assert offer['reply_context_id'] == context_id
    assert svc.reply_context('007', context_id)['remaining_seconds'] == 30
    assert not svc.speech_ready(context_id)['allowed']
    with pytest.raises(RecordedShiftError):
        svc.speech_start(context_id, svc.wall_ms())
    assert log_rows(svc) == [] and source_bytes(folder) == original
    svc.speech_start(queued[0]['utterance_id'], svc.wall_ms())
    svc.speech_finish(queued[0]['utterance_id'])
    logged = log_rows(svc)
    assert len(logged) == 1 and logged[0]['action'] == 'announce' and logged[0]['bid'] == ''


@pytest.mark.parametrize('command, action, bid', [('бери', 'accept', ''), ('ставь двести', 'bid', '200'),
                                                ('пропусти', 'skip', '')])
def test_profitable_smart_reply_before_narration_binds_correct_order_and_logs_driver(
        folder, tmp_path, command, action, bid):
    original = source_bytes(folder)
    svc, timer, _ = build_service(folder, tmp_path, profitable=['3'])
    begin_trip(svc)
    timer.seconds = 4
    # A profitable modal can receive a reply before its TTS job is scheduled.
    offer = svc.smart_offer()
    identity = offer['reply_context_id']
    assert offer['utterance_id'] is None and svc.synthesizer.texts == []
    assert svc.reply_context('007', identity)['remaining_seconds'] == pytest.approx(30)
    before = svc.runtime.snapshot()
    timer.seconds = 5
    svc.capture('silent-command', command, command, svc.wall_ms(), reply_utterance_id=identity)
    body = {'source': 'voice', 'speech_event_id': 'silent-command',
            'context': {'run_id': svc.runtime.run_id, 'reply_context_id': identity}}
    result = svc.command(body)
    assert result['order_id'] == '3'
    assert svc.command(body) == result
    assert len(svc.runtime.actions()) == 2
    assert svc.runtime.actions()[-1]['order_id'] == '3'
    assert svc.runtime.actions()[-1]['action'] == action
    logged = log_rows(svc)
    assert len(logged) == 1 and logged[0]['speaker'] == 'driver'
    assert (logged[0]['text'], logged[0]['order_id'], logged[0]['bid']) == (command, '3', bid)
    assert logged[0]['ts'] == at(5).split('.')[0]
    assert svc.runtime.snapshot()['notifications'][0]['id'] == before['notifications'][0]['id']
    assert source_bytes(folder) == original


@pytest.mark.parametrize('driver, replacement', [('other-driver', None), ('007', 'notification:other-run:other-id'),
                                                ('007', 'notification:test-run:missing')])
def test_profitable_context_rejects_wrong_driver_run_and_unknown_notice(folder, tmp_path, driver, replacement):
    svc, timer, _ = build_service(folder, tmp_path, profitable=['3'])
    begin_trip(svc)
    initial_actions = svc.runtime.actions()
    timer.seconds = 4
    identity = svc.smart_offer()['reply_context_id']
    with pytest.raises(RecordedShiftError):
        svc.reply_context(driver, replacement or identity)
    assert svc.runtime.actions() == initial_actions and log_rows(svc) == []


def test_profitable_context_expires_at_original_notification_ttl(folder, tmp_path):
    svc, timer, _ = build_service(folder, tmp_path, profitable=['3'])
    begin_trip(svc)
    initial_actions = svc.runtime.actions()
    timer.seconds = 4
    identity = svc.smart_offer()['reply_context_id']
    timer.seconds = 33.999
    assert svc.reply_context('007', identity)['remaining_seconds'] == pytest.approx(.001)
    timer.seconds = 34
    with pytest.raises(RecordedShiftError):
        svc.reply_context('007', identity)
    assert log_rows(svc) == [] and svc.runtime.actions() == initial_actions


def overlap_notices(folder):
    data = rows(folder, 'orders')
    next(row for row in data if row[0] == '4')[1] = at(3)
    write(folder, 'orders', data)
    data = rows(folder, 'smart_notifications')
    data[1][3] = at(5)
    write(folder, 'smart_notifications', data)
    distances = rows(folder, 'zone_distances')
    distances.append(['2', '3', 4])  # Both offers are near the active trip's zone 2.
    write(folder, 'zone_distances', distances)


def test_only_current_popup_is_replyable_even_when_multiple_raw_notices_are_live(folder, tmp_path):
    overlap_notices(folder)
    original = source_bytes(folder)
    svc, timer, _ = build_service(folder, tmp_path, profitable=['3', '4'])
    begin_trip(svc)
    timer.seconds = 5
    notices = svc.runtime.snapshot()['notifications']
    assert [row['order_id'] for row in notices] == ['3', '4']
    current, next_id = (stable_context(svc, notice) for notice in notices)
    assert svc.smart_offer()['reply_context_id'] == current
    assert svc.reply_context('007', current)['remaining_seconds'] == pytest.approx(29)
    with pytest.raises(RecordedShiftError):
        svc.reply_context('007', next_id)
    svc.dismissed_notices.add(notices[0]['id'])
    assert svc.smart_offer()['reply_context_id'] == next_id
    with pytest.raises(RecordedShiftError):
        svc.reply_context('007', current)
    assert svc.reply_context('007', next_id)['remaining_seconds'] == pytest.approx(30)
    assert svc.synthesizer.texts == [] and log_rows(svc) == []
    assert source_bytes(folder) == original


def test_captured_reply_cannot_accept_replacement_popup(folder, tmp_path):
    overlap_notices(folder)
    svc, timer, _ = build_service(folder, tmp_path, profitable=['3', '4'])
    begin_trip(svc)
    initial_actions = svc.runtime.actions()
    timer.seconds = 5
    old = svc.smart_offer()
    svc.capture('old-popup', 'бери', 'бери', svc.wall_ms(), reply_utterance_id=old['reply_context_id'])
    svc.dismissed_notices.add(old['notification_id'])
    assert svc.smart_offer()['order']['order_id'] == '4'
    try:
        result = svc.command({'speech_event_id': 'old-popup',
            'context': {'run_id': svc.runtime.run_id, 'reply_context_id': old['reply_context_id']}})
    except RecordedShiftError:
        pass
    else:
        assert result.get('status') not in {'ok', 'accepted', 'queued'}
    assert svc.runtime.actions() == initial_actions
    assert svc.trips.snapshot()['active_order']['order_id'] == '001'
    assert svc.trips.snapshot()['queued_order'] is None


def all_orders_in_initial_feed(folder):
    data = rows(folder, 'orders')
    for row in data:
        row[1] = at(-1)
    write(folder, 'orders', data)
    data = rows(folder, 'feed_snapshots')
    data[0][5:] = ['001;2;3;4', '110;220;330;440']
    write(folder, 'feed_snapshots', data)


@contextmanager
def policy_client(folder, tmp_path, *, profitable=(), **options):
    rt, timer = runtime(folder)
    app = create_recorded_app(folder, runtime=rt, model=SelectiveModel(profitable),
        synthesizer=Speech(tmp_path/'api.wav'), recognizer_factory=Factory(), admin_key='operator',
        pairing_code='1234', warmup=False, output=tmp_path/'api-run', **options)
    svc = app.state.recorded
    svc.router = UiCommandRouter()
    svc.wall_ms = lambda: timer.wall().timestamp()*1000
    with TestClient(app) as client:
        connected = client.post('/demo/connect', json={'pairing_code': '1234'})
        connected.raise_for_status()
        headers = {'Authorization': 'Bearer '+connected.json()['access_token']}
        client.post('/recorded/admin/start', headers={'X-Admin-Key': 'operator'}).raise_for_status()
        yield client, headers, svc, timer


@pytest.mark.parametrize('options, expected, sort', [
    ({}, ['2', '4', '001', '3'], 'profitable_first'),
    ({'feed_order': 'profitable_first'}, ['2', '4', '001', '3'], 'profitable_first'),
    ({'feed_order': 'recorded_exact'}, ['001', '2', '3', '4'], 'recorded_exact'),
])
def test_api_feed_uses_stable_partition_and_freezes_actual_display_order(
        folder, tmp_path, options, expected, sort):
    all_orders_in_initial_feed(folder)
    original = source_bytes(folder)
    with policy_client(folder, tmp_path, profitable=['2', '4'], **options) as (client, headers, svc, timer):
        payload = client.get('/demo/orders', headers=headers).json()
        assert payload['sort'] == sort
        assert [row['order_id'] for row in payload['orders']] == expected
        assert payload['available_count'] == 4
        frozen = [{'order_id': row['order_id'], 'profitable': row['profitable']} for row in payload['orders']]
        assert svc.feed_views[payload['snapshot_id']]['orders'] == frozen
        assert client.get('/demo/orders', headers=headers).json()['snapshot_id'] == payload['snapshot_id']
        assert [row['order_id'] for row in svc.runtime.snapshot()['feed']['orders']] == ['001', '2', '3', '4']
        timer.seconds = 1
        svc.capture('take-first', 'прими первый заказ', 'прими первый заказ', svc.wall_ms())
        reply = client.post('/demo/recorded/command', headers=headers,
            json={'speech_event_id': 'take-first', 'context': {'run_id': svc.runtime.run_id,
                  'snapshot_id': payload['snapshot_id'], 'orders': frozen, 'screen': 'orders'}})
        reply.raise_for_status()
        assert reply.json()['order_id'] == expected[0]
        assert svc.trips.snapshot()['active_order']['order_id'] == expected[0]
        assert svc.runtime.actions()[0]['order_id'] == expected[0]
        assert source_bytes(folder) == original


def test_raw_notification_api_keeps_unprofitable_orders_and_nearby_popup(folder, tmp_path):
    overlap_notices(folder)
    original = source_bytes(folder)
    with policy_client(folder, tmp_path) as (client, headers, svc, timer):
        begin_trip(svc)
        timer.seconds = 5
        svc.tick()
        raw = client.get('/demo/recorded/notifications', headers=headers).json()['notifications']
        assert [notice['order_id'] for notice in raw] == ['3', '4']
        offer = client.get('/demo/smart-offer', headers=headers).json()['offer']
        assert offer['order']['order_id'] == '3' and offer['order']['profitable'] is False
        assert svc.reply_context('007', stable_context(svc, raw[0]))['remaining_seconds'] == 29
        with pytest.raises(RecordedShiftError):
            svc.reply_context('007', stable_context(svc, raw[1]))
        queued = svc.poll()['utterances']
        assert len(queued) == 1 and queued[0]['action'] == 'announce'
        assert log_rows(svc) == []
        assert source_bytes(folder) == original
