"""Trip overlays and advice share the recorded clock without rewriting CSV."""
import csv
import copy
import hashlib
from concurrent.futures import Future

import pytest
from fastapi.testclient import TestClient

from driver_demand.backend.recorded_shift import RecordedShiftError
from driver_demand.backend.recorded_assistant import RecordedAssistant
from driver_demand.backend.ui_commands import UiCommandRouter
from driver_demand.recorded_server import create_recorded_app
from test_recorded_assistant import service, Model, Speech, Factory, log_rows
from test_recorded_shift import folder, runtime, write, rows, at


def button(svc, text, key, **context):
    return svc.command({'source': 'button', 'text': text, 'event_id': key,
                        'context': {'run_id': svc.runtime.run_id, **context}})


def test_slow_synthesis_keeps_http_command_successful_on_python310(folder, tmp_path):
    class SlowSpeech:
        ready, error = True, None
        def submit(self, text):
            return Future()  # Deliberately still rendering after the 120 ms budget.
        def close(self):
            pass

    rt, timer = runtime(folder)
    app = create_recorded_app(folder, runtime=rt, model=Model(), synthesizer=SlowSpeech(),
        recognizer_factory=Factory(), admin_key='operator', pairing_code='1234', warmup=False, output=tmp_path/'run')
    with TestClient(app) as client:
        paired = client.post('/demo/connect', json={'pairing_code': '1234'}).json()
        headers = {'Authorization': 'Bearer '+paired['access_token']}
        client.post('/recorded/admin/start', headers={'X-Admin-Key': 'operator'}).raise_for_status()
        result = client.post('/demo/recorded/command', headers=headers, json={
            'source': 'button', 'text': 'В каком мы районе?', 'event_id': 'slow-tts',
            'context': {'run_id': rt.run_id}})
        assert result.status_code == 200
        reply_id = result.json()['utterance_id']
        queued = client.get('/demo/recorded/utterances', headers=headers).json()['utterances']
        assert any(row['utterance_id'] == reply_id and not row['audio_ready'] for row in queued)


@pytest.fixture
def advice_service(folder, tmp_path):
    write(folder, 'orders', [[str(i), at(-1), '1', '2', 2000, 300, 250+i, 300+i]
                             for i in range(1, 7)])
    write(folder, 'smart_notifications', [])
    write(folder, 'feed_snapshots', [
        ['shift-01', '007', at(0), '1', 15000, '1;2;3;4;5;6', '10;20;30;40;50;60'],
        ['shift-01', '007', at(10), '1', 15000, '6;5;4;3;2', '60;50;40;30;20'],
        ['shift-01', '007', at(600), '1', 15000, '6;5;4;3;2', '60;50;40;30;20'],
    ])
    rt, timer = runtime(folder)
    svc = RecordedAssistant(rt, Model(), Speech(tmp_path/'advice.wav'), tmp_path/'advice-logs',
                            router=UiCommandRouter(), wall_ms=lambda: timer.wall().timestamp()*1000)
    svc.start()
    result = svc.command({'source': 'button', 'text': 'Выгодные заказы', 'event_id': 'advice',
        'requested_action': 'orders', 'context': {'run_id': rt.run_id}})['assistant_result']
    context = {'run_id': rt.run_id, 'screen': 'assistant', 'advice_view_id': result['advice_view_id'],
               'orders': [{'order_id': row['order_id'], 'profitable': row['profitable']}
                          for row in result['orders'][:5]]}
    return svc, timer, result, context


def test_advice_view_accepts_visible_top_five_without_full_feed_context(advice_service):
    svc, timer, result, context = advice_service
    assert len(result['orders']) == 6 and len(context['orders']) == 5
    assert len(result['advice_view_id']) == 32
    assert result['advice_view_expires_epoch_ms'] == svc.wall_ms()+120000
    # Actual captured speech uses the UI-issued view, not the current whole feed.
    svc.capture('take-fifth', 'прими пятый заказ', 'прими пятый заказ', svc.wall_ms())
    response = svc.command({'speech_event_id': 'take-fifth', 'context': context})
    assert response['status'] == 'accepted' and response['order_id'] == '5'
    assert svc.runtime.snapshot()['feed']['orders'][0]['order_id'] == '1'


@pytest.mark.parametrize('tamper', ['missing_token', 'unknown_token', 'reorder', 'subset', 'extra', 'badge', 'id_type'])
def test_advice_view_rejects_tampered_context_without_mutation(advice_service, tamper):
    svc, _, _, original = advice_service
    context = copy.deepcopy(original)
    if tamper == 'missing_token':
        context.pop('advice_view_id')
    elif tamper == 'unknown_token':
        context['advice_view_id'] = '0'*32
    elif tamper == 'reorder':
        context['orders'].reverse()
    elif tamper == 'subset':
        context['orders'].pop()
    elif tamper == 'extra':
        context['orders'].append({'order_id': '6', 'profitable': True})
    elif tamper == 'badge':
        context['orders'][0]['profitable'] = False
    elif tamper == 'id_type':
        context['orders'][0]['order_id'] = 1
    response = button(svc, 'Прими первый заказ', 'tampered', **context)
    assert response['status'] == 'clarify'
    assert svc.runtime.actions() == [] and svc.trips.snapshot()['active_order'] is None


def test_advice_ordinal_does_not_shift_when_first_order_disappears(advice_service):
    svc, timer, _, context = advice_service
    timer.seconds = 10
    gone = button(svc, 'Прими первый выгодный заказ', 'gone-first', **context)
    assert gone['status'] == 'clarify' and svc.runtime.actions() == []
    # A changed feed may retain the second issued card; its frozen index is still 2.
    still_visible = button(svc, 'Прими второй заказ', 'same-second', **context)
    assert still_visible['status'] == 'accepted' and still_visible['order_id'] == '2'
    assert svc.runtime.snapshot()['feed']['orders'][0]['order_id'] == '6'


def test_advice_view_expiry_run_and_screen_are_bound(advice_service):
    svc, timer, _, context = advice_service
    bad_run = dict(context, run_id='previous-run')
    with pytest.raises(RecordedShiftError):
        button(svc, 'Прими второй заказ', 'old-run', **bad_run)
    timer.seconds = 120
    expired = button(svc, 'Прими второй заказ', 'expired', **context)
    assert expired['status'] == 'clarify' and 'устарел' in expired['speech_text']
    assert svc.runtime.actions() == []


def test_advice_token_does_not_bypass_full_feed_validation(advice_service):
    svc, _, _, context = advice_service
    context = dict(context, screen='orders', snapshot_id=svc.snapshot_id(svc.runtime.snapshot()))
    assert button(svc, 'Прими первый заказ', 'not-feed', **context)['status'] == 'clarify'
    assert svc.runtime.actions() == []


def test_issued_feed_order_survives_new_snapshot_without_changing_original_index(advice_service):
    svc, timer, _, _ = advice_service
    state = svc.runtime.snapshot()
    cards = [svc.card(row, state) for row in state['feed']['orders']]
    context = {'screen': 'orders', 'snapshot_id': svc.issue_feed_view(state, cards),
               'orders': [{'order_id': row['order_id'], 'profitable': row['profitable']} for row in cards]}
    timer.seconds = 10
    assert button(svc, 'Прими первый заказ', 'feed-gone', **context)['status'] == 'clarify'
    tampered = copy.deepcopy(context)
    tampered['orders'][1]['profitable'] = False
    assert button(svc, 'Прими второй заказ', 'feed-tampered', **tampered)['status'] == 'clarify'
    response = button(svc, 'Прими второй выгодный заказ', 'feed-same-id', **context)
    assert response['status'] == 'accepted' and response['order_id'] == '2'
    timer.seconds = 120
    assert button(svc, 'Открой третий заказ', 'feed-expired', **context)['status'] == 'clarify'


def test_trip_nearby_negative_smart_keeps_popup_and_voice_context_without_profitable_claim(service, folder):
    svc, timer, model = service
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob('*.csv')}
    svc.tick()
    assert svc.poll()['utterances'] == [] and svc.smart_offer() is None
    svc.perform('accept', '001', event_id='take-current', run_id=svc.runtime.run_id)
    model.predict = lambda order, context, at: {'probability': .1, 'profitable': False,
                                               'recommended_bid': order['recommended_price']}
    timer.seconds = 4
    original = svc.runtime.snapshot()
    synthesized = list(svc.synthesizer.texts)
    assert [notice['order_id'] for notice in original['notifications']] == ['3']
    context_id = 'notification:'+svc.runtime.run_id+':'+original['notifications'][0]['id']
    # Nearby recorded delivery is eligible even when its estimate is negative.
    # Polling retains one audio item and never fabricates actual playback.
    for _ in range(3):
        svc.tick()
        offer = svc.smart_offer()
        assert offer['reply_context_id'] == context_id and offer['order']['profitable'] is False
        queued = svc.poll()['utterances']
        assert len(queued) == 1 and queued[0]['action'] == 'announce'
        assert not queued[0]['text'].startswith('Выгодный заказ')
    assert svc.reply_context('007', context_id)['remaining_seconds'] == 30
    assert len(svc.synthesizer.texts) == len(synthesized) + 1
    assert log_rows(svc) == []
    assert [(row['action'], row['order_id']) for row in svc.runtime.actions()] == [('accept', '001')]

    assert svc.trips.snapshot()['active_order']['order_id'] == '001'
    assert svc.trips.snapshot()['queued_order'] is None
    assert svc.runtime.snapshot() == original
    assert hashes == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob('*.csv')}


def test_retired_feed_short_reply_cannot_accept_new_smart_order_or_old_order(service):
    svc, timer, _ = service
    # An already delivered legacy feed announcement can still send late ACKs,
    # but must never become an actionable reply context under the silent policy.
    feed = svc._enqueue('Район 1, 250 рублей.', svc.runtime.snapshot(),
                        order='001', action='recommend', source='feed')
    svc.speech_start(feed['utterance_id'], svc.wall_ms())
    svc.speech_finish(feed['utterance_id'])
    svc.perform('accept', '001', event_id='take-current', run_id=svc.runtime.run_id)
    timer.seconds = 5
    offer = svc.smart_offer()
    svc.capture('stale-short', 'Бери', 'Бери', svc.wall_ms(), reply_utterance_id=feed['utterance_id'])
    with pytest.raises(RecordedShiftError):
        svc.command({'speech_event_id': 'stale-short', 'context': {
            'run_id': svc.runtime.run_id, 'notification_id': offer['notification_id']}})
    assert [(row['action'], row['order_id']) for row in svc.runtime.actions()] == [('accept', '001')]
    assert svc.trips.snapshot()['active_order']['order_id'] == '001'


def test_each_csv_notice_remains_available_despite_requested_advice_already_spoken_and_multiple_waves(folder, tmp_path):
    distances = rows(folder, 'zone_distances')
    distances.append(['3', '1', 4])  # Every wave is near the accepted order 2's destination.
    write(folder, 'zone_distances', distances)
    write(folder, 'smart_notifications', [
        ['shift-01', '007', '001', at(4), '1', 275, 110, 1],
        ['shift-01', '007', '3', at(4), '1', 425, 350, 1],
        ['shift-01', '007', '001', at(6), '1', 280, 100, 2],
    ])
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob('*.csv')}
    rt, timer = runtime(folder)
    svc = RecordedAssistant(rt, Model(), Speech(tmp_path/'notices.wav'), tmp_path/'log',
                            router=UiCommandRouter(), wall_ms=lambda: timer.wall().timestamp()*1000)
    svc.start()
    # Explicit requested advice may have covered an order before the trip.
    # Unlike automatic feed speech, source=reply remains supported.
    speech = svc._enqueue('Район 1, ставка 300 рублей.', rt.snapshot(),
                          order='001', action='recommend', bid=300)
    svc.speech_start(speech['utterance_id'], svc.wall_ms())
    svc.speech_finish(speech['utterance_id'])
    timer.seconds = 5
    svc.perform('accept', '2', event_id='take-current', run_id=rt.run_id)
    timer.seconds = 6
    original = rt.snapshot()
    observed = []
    contexts = []
    for index in range(3):
        offer = svc.smart_offer()
        observed.append((offer['notification_id'], offer['order']['order_id'], offer['order']['offered_price']))
        contexts.append(offer['reply_context_id'])
        assert svc.reply_context('007', offer['reply_context_id'])['remaining_seconds'] == offer['remaining_seconds']
        svc.tick()
        voice = svc.smart_offer()['utterance_id']
        if offer['order']['order_id'] == '001':
            assert voice is None  # Earlier requested advice already covered this order.
            assert not any(v['source'] == 'notification' and v['order_id'] == '001' for v in svc.utterances.values())
        else:
            assert voice and svc.utterances[voice]['notification_id'] == offer['notification_id']
            # Repeated polling must retain one planned announcement. Only its
            # actual playback makes this second distinct order spoken.
            svc.tick()
            assert svc.smart_offer()['utterance_id'] == voice
            svc.speech_start(voice, svc.wall_ms())
            svc.speech_finish(voice)
            svc.tick()
            assert sum(v['source'] == 'notification' and v['order_id'] == '3' for v in svc.utterances.values()) == 1
        context = {'notification_id': offer['notification_id'], 'reply_context_id': offer['reply_context_id']}
        result = button(svc, 'Пропустить', f'skip-wave-{index}', **context)
        assert result['status'] == 'skipped' and result['order_id'] == offer['order']['order_id']
        assert button(svc, 'Пропустить', f'skip-wave-{index}', **context) == result
        assert len(rt.actions()) == index + 2
        # Clear only the command response playback for the next serial narration.
        for value in svc.utterances.values():
            if value['source'] == 'reply':
                value['cancelled'] = True
    assert [row[1:] for row in observed] == [('001', 275), ('3', 425), ('001', 280)]
    assert len({row[0] for row in observed}) == 3 and svc.smart_offer() is None
    assert len(set(contexts)) == 3
    assert [(row['action'], row['order_id']) for row in rt.actions()] == [
        ('accept', '2'), ('skip', '001'), ('skip', '3'), ('skip', '001')]
    assert [(row['speaker'], row['order_id']) for row in log_rows(svc)] == [('assistant', '001'), ('assistant', '3')]
    assert rt.snapshot() == original
    assert hashes == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob('*.csv')}


@pytest.mark.parametrize('action,transport', [('accept', 'smart'), ('bid', 'smart'), ('accept', 'direct'),
                                             ('bid', 'direct'), ('accept', 'advice'), ('bid', 'advice')])
def test_api_smart_queue_survives_notice_and_feed_expiry_then_promotes(folder, tmp_path, action, transport):
    notices = rows(folder, 'smart_notifications')
    notices[0][5] = 425  # The notification's source price differs from the order row's 450.
    write(folder, 'smart_notifications', notices)
    feeds = rows(folder, 'feed_snapshots')
    feeds.insert(3, ['shift-01', '007', at(35), '2', 15000, '', ''])
    write(folder, 'feed_snapshots', feeds)
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob('*.csv')}
    rt, timer = runtime(folder)
    app = create_recorded_app(folder, runtime=rt, model=Model(), synthesizer=Speech(tmp_path/'chain.wav'),
        recognizer_factory=Factory(), admin_key='operator', pairing_code='1234', warmup=False, output=tmp_path/'run')
    with TestClient(app) as client:
        pair = client.post('/demo/connect', json={'pairing_code': '1234'}).json()
        headers = {'Authorization': 'Bearer '+pair['access_token']}
        client.post('/recorded/admin/start', headers={'X-Admin-Key': 'operator'}).raise_for_status()
        client.post('/demo/orders/001/accept', headers=headers, json={'run_id': rt.run_id}).raise_for_status()
        timer.seconds = 10
        offer = client.get('/demo/smart-offer', headers=headers).json()['offer']
        assert offer['order']['offered_price'] == 425
        body = {'run_id': rt.run_id, 'event_id': 'next', 'action': action,
                'notification_id': offer['notification_id']}
        if action == 'bid':
            body['price'] = 300
        path = f"/demo/smart-offer/{offer['id']}/respond" if transport == 'smart' else f'/demo/orders/3/{action}'
        if transport == 'advice':
            advice = client.post('/demo/recorded/command', headers=headers, json={
                'source': 'button', 'text': 'Выгодные заказы', 'requested_action': 'orders',
                'context': {'run_id': rt.run_id}}).json()['assistant_result']
            shown = advice['orders'][:5]
            assert shown[0]['offered_price'] == 425
            assert shown[0]['recorded_notification_id'] == offer['notification_id']
            path = '/demo/recorded/command'
            body = {'source': 'button', 'event_id': 'next',
                    'text': 'Прими первый заказ' if action == 'accept' else 'Предложи первому заказу 300 рублей',
                    'context': {'run_id': rt.run_id, 'screen': 'assistant', 'advice_view_id': advice['advice_view_id'],
                                'orders': [{'order_id': row['order_id'], 'profitable': row['profitable']} for row in shown]}}
        response = client.post(path, headers=headers, json=body)
        response.raise_for_status()
        queued = response.json()
        assert queued['status'] == 'queued'
        assert queued['session']['active_order_id'] == '001' and queued['session']['queued_order_id'] == '3'
        assert queued['queued_order']['offered_price'] == (300 if action == 'bid' else 425)
        assert queued['queued_order']['recorded_notification_id'] == offer['notification_id']
        if action == 'bid':
            assert queued['simulated_acceptance'] and queued['passenger_accepted'] is None
        timer.seconds = 40
        before = rt.snapshot()
        assert not before['feed']['orders'] and not before['notifications']
        saved = client.get('/demo/trip-state', headers=headers).json()
        assert saved['queued_order']['order_id'] == '3'
        complete = client.post('/demo/orders/001/complete', headers=headers, json={'run_id': rt.run_id}).json()
        assert complete['trip_snapshot']['order']['order_id'] == '3'
        assert complete['session']['queued_order_id'] is None
        client.post('/demo/orders/3/complete', headers=headers, json={'run_id': rt.run_id}).raise_for_status()
        assert client.get('/demo/income', headers=headers).json()['total'] == (550 if action == 'bid' else 675)
        assert rt.actions()[-1]['action'] == 'complete' and rt.actions()[-1]['order_id'] == '3'
        assert rt.snapshot() == before and log_rows(app.state.recorded) == []
    assert hashes == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob('*.csv')}


def test_accept_snapshot_survives_feed_and_complete_promotes_smart_queue_without_seek(service):
    svc, timer, _ = service
    before = svc.runtime.snapshot()
    first = button(svc, 'Бери', 'accept-first', selected_order_id='001')
    assert first['status'] == 'accepted' and first['ui_action'] == 'trip'
    assert first['trip_snapshot']['order']['status'] == 'accepted'
    assert first['session']['active_order_id'] == '001'
    assert first['trip_snapshot']['order']['source_kind'] == 'recorded_counterfactual'
    assert first['trip_snapshot']['order']['estimated_completion']
    assert svc.runtime.snapshot() == before
    timer.seconds = 10
    svc.utterances[first['utterance_id']]['cancelled'] = True
    svc.tick()
    offer = svc.poll()['smart_offer']
    assert offer['order']['order_id'] == '3'
    assert offer['id'] == svc.runtime.run_id+':'+offer['notification_id']
    # Buttons can act before narration starts; a voice response requires ASR.
    queued = button(svc, 'Бери', 'accept-next', notification_id=offer['notification_id'])
    assert queued['status'] == 'queued'
    assert queued['queued_order']['queue_after_order_id'] == '001'
    assert queued['trip_snapshot']['order']['order_id'] == '001'
    timer.seconds = 11
    before = svc.runtime.snapshot()
    done = button(svc, 'Заверши поездку', 'finish-first', current_order_id='001')
    assert done['status'] == 'completed'
    assert done['trip_snapshot']['order']['order_id'] == '3'
    assert done['trip_snapshot']['order']['status'] == 'accepted'
    assert done['session']['queued_order_id'] is None
    assert svc.trips.income()['total'] == 250
    assert svc.runtime.snapshot() == before
    assert log_rows(svc) == []  # No playback ACK was fabricated.


def test_bid_models_demo_acceptance_without_claiming_recorded_passenger_acceptance(service):
    svc, timer, _ = service
    before = svc.runtime.snapshot()
    result = button(svc, 'Ставь 200 рублей', 'proposal', selected_order_id='001')
    assert result['status'] == 'accepted' and result['passenger_accepted'] is None
    assert result['simulated_acceptance'] is True
    assert result['session']['active_order_id'] == '001'
    assert result['trip_snapshot']['order']['offered_price'] == 200
    assert result['trip_snapshot']['order']['source_offered_price'] == 250
    assert 'смоделировано' in result['message']
    assert svc.trips.income()['total'] == 0
    assert svc.runtime.snapshot() == before
    assert button(svc, 'Ставь 200 рублей', 'proposal', selected_order_id='001') == result
    assert len(svc.trips.snapshot()['bids']) == 1
    timer.seconds = 11  # The accepted source has disappeared from the feed.
    done = button(svc, 'Заверши поездку', 'finish-bid', current_order_id='001')
    assert done['status'] == 'completed' and svc.trips.income()['total'] == 200


def test_active_trip_never_auto_completes_and_can_be_closed_after_csv_end(service):
    svc, timer, _ = service
    button(svc, 'Бери', 'take', selected_order_id='001')
    timer.seconds = 800
    svc.tick()
    assert svc.trip_snapshot()['order']['order_id'] == '001'
    assert svc.trips.income()['total'] == 0
    before = svc.runtime.snapshot()
    assert before['status'] == 'finished'
    result = button(svc, 'Заверши поездку', 'late-finish', current_order_id='001')
    assert result['status'] == 'completed' and result['utterance_id'] is None
    assert result['trip_snapshot']['order'] is None
    assert svc.runtime.snapshot() == before
    assert svc.trips.income()['total'] == 250
    assert svc.trips.snapshot()['actions'][-1]['action'] == 'complete'


def test_finished_recording_allows_readonly_buttons_without_audio_but_no_new_mutations(service):
    svc, timer, _ = service
    button(svc, 'Бери', 'take', selected_order_id='001')
    button(svc, 'Заверши поездку', 'finish', current_order_id='001')
    timer.seconds = 601
    before = svc.runtime.snapshot()
    spoken = list(svc.synthesizer.texts)
    for action in ('waiting_zone', 'shift_plan', 'orders', 'bid', 'after_dropoff', 'break', 'daily_report'):
        value = svc.command({'source': 'button', 'text': 'Показать', 'event_id': 'end-'+action,
            'requested_action': action, 'context': {'run_id': svc.runtime.run_id, 'selected_order_id': '4'}})
        assert value['assistant_result']['action'] == action
        assert value['utterance_id'] is None
        if action == 'daily_report':
            assert value['assistant_result']['gross_revenue'] == 250
    for text in ('Открой доходы', 'В каком мы районе?', 'Помощь', 'Закрой окно'):
        assert button(svc, text, 'readonly-'+str(len(text)))['utterance_id'] is None
    for text in ('Бери', 'Ставь 200 рублей'):
        with pytest.raises(RecordedShiftError):
            button(svc, text, 'forbidden-'+str(len(text)), selected_order_id='4')
    assert svc.runtime.snapshot() == before and svc.synthesizer.texts == spoken
    assert svc.trips.income()['gross_revenue'] == 250
    assert svc.trips.income()['completed_rides'] == 1


def test_accept_complete_idempotency_stale_run_and_wrong_trip_are_guarded(service):
    svc, timer, _ = service
    first = svc.perform('accept', '001', event_id='take', run_id=svc.runtime.run_id)
    timer.seconds = 11
    # Retry acknowledges the same committed operation even when the feed moved.
    assert svc.perform('accept', '001', event_id='take', run_id=svc.runtime.run_id) == first
    for action, order, key, run in [('accept', '3', 'take', svc.runtime.run_id),
                                  ('complete', '3', 'wrong-trip', svc.runtime.run_id),
                                  ('complete', '001', 'stale', 'old-run')]:
        with pytest.raises(RecordedShiftError):
            svc.perform(action, order, event_id=key, run_id=run)
    assert svc.trip_snapshot()['order']['order_id'] == '001'
    done = svc.perform('complete', '001', event_id='done', run_id=svc.runtime.run_id)
    assert svc.perform('complete', '001', event_id='done', run_id=svc.runtime.run_id) == done
    assert svc.trips.income()['completed_count'] == 1


def test_smart_ttl_and_dismissal_leave_all_recorded_notifications_unchanged(service):
    svc, timer, _ = service
    svc.perform('accept', '001', event_id='take-current', run_id=svc.runtime.run_id)
    timer.seconds = 10
    svc.tick()
    offer = svc.poll()['smart_offer']
    before = svc.runtime.snapshot()
    result = button(svc, 'Пропустить', 'skip', notification_id=offer['notification_id'])
    assert result['status'] == 'skipped' and svc.poll()['smart_offer'] is None
    assert svc.runtime.snapshot() == before and len(before['notifications']) == 1
    timer.seconds = 34.001
    late = button(svc, 'Бери', 'late', notification_id=offer['notification_id'], selected_order_id='3')
    assert late['status'] == 'clarify'
    assert svc.trip_snapshot()['order']['order_id'] == '001'


def test_smart_modal_is_independent_of_serial_audio_and_remains_until_csv_expiry(service):
    svc, timer, _ = service
    svc.perform('accept', '001', event_id='take-current', run_id=svc.runtime.run_id)
    timer.seconds = 10
    svc.tick()
    notice = svc.poll()['smart_offer']
    assert notice is not None
    reply = svc._enqueue('Ответ на вопрос.', svc.runtime.snapshot())
    assert svc.poll()['utterances'][0]['utterance_id'] == reply['utterance_id']
    assert svc.poll()['smart_offer']['id'] == notice['id']
    svc.speech_start(reply['utterance_id'], svc.wall_ms())
    assert svc.poll()['smart_offer']['id'] == notice['id']
    svc.speech_finish(reply['utterance_id'])
    assert svc.poll()['smart_offer']['id'] == notice['id']
    svc.speech_start(notice['utterance_id'], svc.wall_ms())
    svc.speech_finish(notice['utterance_id'])
    svc.tick()
    assert svc.poll()['smart_offer']['id'] == notice['id']
    timer.seconds = 34
    assert svc.poll()['smart_offer'] is None


def test_notification_only_advice_bid_logs_exact_order_and_amount_on_actual_playback(service):
    svc, timer, _ = service
    timer.seconds = 10
    assert svc.runtime.snapshot()['feed']['orders'] == []
    response = svc.command({'source': 'button', 'text': 'Ставка', 'requested_action': 'bid', 'event_id': 'advice',
        'context': {'run_id': svc.runtime.run_id, 'selected_order_id': '3'}})
    answer = response['assistant_result']
    assert answer['order_id'] == response['order_id'] == '3'
    assert answer['recommended_price'] == 500
    assert answer['utterance_id'] == response['utterance_id']
    assert svc.runtime.actions() == []
    assert log_rows(svc) == []
    svc.speech_start(response['utterance_id'], svc.wall_ms())
    svc.speech_finish(response['utterance_id'])
    row = log_rows(svc)[0]
    assert row['order_id'] == '3' and row['bid'] == '500'


def test_seven_explicit_function_buttons_override_navigation_but_voice_cannot_override_intent(service):
    svc, timer, _ = service
    for index, action in enumerate(('waiting_zone', 'shift_plan', 'orders', 'bid', 'after_dropoff', 'break', 'daily_report')):
        response = svc.command({'source': 'button', 'text': 'Открой заказы', 'requested_action': action,
            'event_id': f'function-{index}', 'context': {'run_id': svc.runtime.run_id, 'selected_order_id': '001'}})
        assert response['assistant_result']['action'] == action
        assert response['assistant_result']['utterance_id'] == response['utterance_id']
    timer.seconds = 1
    svc.capture('no', 'не бери заказ', 'не бери заказ', svc.wall_ms())
    result = svc.command({'speech_event_id': 'no', 'requested_action': 'orders',
                          'context': {'run_id': svc.runtime.run_id, 'selected_order_id': '001'}})
    assert result['status'] == 'clarify' and result['assistant_result'] is None
    assert svc.runtime.actions() == []


def test_active_voice_navigation_cannot_leave_trip_and_stale_completion_cannot_finish_next(service):
    svc, timer, _ = service
    button(svc, 'Бери', 'take', selected_order_id='001')
    result = button(svc, 'Открой заказы', 'navigate')
    assert result['ui_action'] == 'trip'
    info = button(svc, 'Расскажи о текущей поездке', 'info')
    assert '250' in info['text'] and 'района 1' in info['text']
    wrong = button(svc, 'Заверши поездку', 'wrong', current_order_id='different')
    assert wrong['status'] == 'clarify' and svc.trip_snapshot()['order']['order_id'] == '001'
    for tab in ('доходы', 'оплату', 'приоритет', 'район'):
        result = button(svc, 'Открой '+tab, 'tab-'+tab)
        assert result['ui_action'] == 'trip' and 'завершите' in result['speech_text']
    svc.capture('unbound-complete', 'Заверши поездку', 'Заверши поездку', svc.wall_ms())
    incomplete = svc.command({'speech_event_id': 'unbound-complete', 'context': {'run_id': svc.runtime.run_id}})
    assert incomplete['status'] == 'clarify' and svc.trip_snapshot()['order']['order_id'] == '001'


def test_api_trip_overlay_income_auth_and_read_only_csv(folder, tmp_path):
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob('*.csv')}
    rt, timer = runtime(folder)
    app = create_recorded_app(folder, runtime=rt, model=Model(), synthesizer=Speech(tmp_path/'a.wav'),
        recognizer_factory=Factory(), admin_key='operator', pairing_code='1234', warmup=False, output=tmp_path/'run')
    with TestClient(app) as client:
        paired = client.post('/demo/connect', json={'pairing_code': '1234'}).json()
        headers = {'Authorization': 'Bearer '+paired['access_token']}
        client.post('/recorded/admin/start', headers={'X-Admin-Key': 'operator'}).raise_for_status()
        assert client.get('/demo/trip-state').status_code == 401
        before = client.get('/demo/orders', headers=headers).json()
        assert client.post('/demo/orders/001/accept', headers=headers, json={'run_id': 'old'}).status_code == 409
        accept = client.post('/demo/orders/001/accept', headers=headers, json={'run_id': rt.run_id, 'event_id': 'take'})
        accept.raise_for_status()
        assert accept.json()['trip_snapshot']['session']['active_order_id'] == '001'
        assert client.get('/demo/trip-state', headers=headers).json()['order']['order_id'] == '001'
        assert client.get('/demo/orders', headers=headers).json()['orders'] == before['orders']
        timer.seconds = 11
        display = client.get('/demo/orders', headers=headers).json()
        assert display['sort'] == 'profitable_first'
        assert [row['order_id'] for row in display['orders']] == ['3']
        assert display['orders'][0]['is_smart_notification'] is True
        assert rt.snapshot()['feed']['orders'] == []  # Presentation never rewrites the recorded snapshot.
        assert client.get('/demo/trip-state', headers=headers).json()['order']['order_id'] == '001'
        notices = client.get('/demo/recorded/notifications', headers=headers).json()['notifications']
        assert len(notices) == 1
        disabled = client.post('/demo/notifications', headers=headers, json={'enabled': False})
        assert disabled.json()['notifications_enabled'] is False
        assert client.get('/demo/recorded/notifications', headers=headers).json()['notifications'] == notices
        assert client.get('/demo/smart-offer', headers=headers).json()['offer'] is None
        completed = client.post('/demo/orders/001/complete', headers=headers, json={'run_id': rt.run_id, 'event_id': 'done'})
        completed.raise_for_status()
        assert completed.json()['trip_snapshot']['order'] is None
        assert client.get('/demo/income', headers=headers).json()['total'] == 250
        assert rt.snapshot()['elapsed_seconds'] == 11
        # A second successful connection invalidates the first client's token.
        client.post('/demo/connect', json={'pairing_code': '1234'}).raise_for_status()
        assert client.get('/demo/session', headers=headers).status_code == 401
    assert hashes == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob('*.csv')}
