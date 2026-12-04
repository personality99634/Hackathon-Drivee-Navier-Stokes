"""Smart delivery follows the map's CSV links; profitability changes narration."""

import pytest

from driver_demand.backend.recorded_shift import RecordedShiftError
from test_recorded_assistant import begin_trip, log_rows
from test_recorded_recommendation_policy import build_service, source_bytes, stable_context
from test_recorded_shift import at, folder, rows, write


def directional_city(folder):
    # Zone 1's fifth neighbour is 6. Zone 2's fifth neighbour is 1.
    write(folder, 'zone_distances', [
        ['1', '1', 0], ['1', '2', 1], ['1', '3', 2], ['1', '4', 3], ['1', '5', 4], ['1', '6', 5],
        ['2', '1', 10], ['2', '3', 1], ['2', '4', 2], ['2', '5', 3], ['2', '6', 4],
    ])
    orders = rows(folder, 'orders')
    next(row for row in orders if row[0] == '4')[1:3] = [at(3), '6']
    write(folder, 'orders', orders)
    notices = rows(folder, 'smart_notifications')
    notices[1][3:5] = [at(4), '1']
    write(folder, 'smart_notifications', notices)


@pytest.mark.parametrize('on_trip,expected,origin', [(False, '3', '1'), (True, '4', '2')])
def test_popup_uses_current_feed_zone_or_active_trip_destination_not_notification_order(
        folder, tmp_path, on_trip, expected, origin):
    directional_city(folder)
    original = source_bytes(folder)
    svc, timer, model = build_service(folder, tmp_path)
    if on_trip:
        begin_trip(svc)
    timer.seconds = 3.9
    assert svc.smart_offer() is None
    assert not {'3', '4'} & {order['order_id'] for order, _, _ in model.observed}
    timer.seconds = 4
    before = svc.runtime.snapshot()
    assert before['driver_zone'] == '1'
    assert [notice['order_id'] for notice in before['notifications']] == ['3', '4']
    svc.tick()
    offer = svc.smart_offer()
    assert offer['order']['order_id'] == expected
    assert offer['origin_zone'] == origin
    assert offer['context_kind'] == ('trip' if on_trip else 'feed')
    assert offer['current_order_id'] == ('001' if on_trip else None)
    assert offer['order']['profitable'] is False
    assert svc.reply_context('007', offer['reply_context_id']) == {'remaining_seconds': 30}
    other = next(n for n in before['notifications'] if n['order_id'] != expected)
    with pytest.raises(RecordedShiftError):
        svc.reply_context('007', stable_context(svc, other))
    queued = svc.poll()['utterances']
    assert len(queued) == 1 and queued[0]['order_id'] == expected
    assert queued[0]['action'] == 'announce'
    assert len(queued[0]['text'].split()) <= 12
    assert not queued[0]['text'].startswith('Выгодный заказ')
    assert svc.runtime.snapshot() == before and source_bytes(folder) == original
    assert log_rows(svc) == []


@pytest.mark.parametrize('profitable,action', [(True, 'recommend'), (False, 'announce'), (None, 'announce')])
def test_nearby_notice_is_shown_regardless_of_profitability_and_has_short_honest_narration(
        folder, tmp_path, profitable, action):
    svc, timer, model = build_service(folder, tmp_path)
    model.predict = lambda order, context, at: {
        'probability': .9 if profitable else None, 'profitable': profitable,
        'recommended_bid': order['recommended_price']}
    timer.seconds = 4
    svc.tick()
    offer = svc.smart_offer()
    assert offer['order']['order_id'] == '3' and offer['order']['profitable'] is profitable
    narration = svc.poll()['utterances'][0]
    assert narration['action'] == action
    assert narration['text'].startswith('Выгодный заказ') is (profitable is True)
    assert len(narration['text'].split()) <= 12
    assert offer['speech_text'] == narration['text']
    svc.speech_start(narration['utterance_id'], svc.wall_ms())
    svc.speech_finish(narration['utterance_id'])
    logged = log_rows(svc)
    assert len(logged) == 1 and logged[0]['action'] == action
    assert logged[0]['text'] == narration['text']
    assert logged[0]['bid'] == ('500' if profitable else '')


def test_popup_profitability_uses_delivered_notification_price(folder, tmp_path):
    notices = rows(folder, 'smart_notifications')
    notices[0][5] = 515  # The underlying order costs 450.
    write(folder, 'smart_notifications', notices)
    original = source_bytes(folder)
    svc, timer, model = build_service(folder, tmp_path)
    observed_prices = []

    def quote_model(order, context, *, at):
        observed_prices.append(order['passenger_price'])
        return {'probability': .9 if order['passenger_price'] >= 500 else .1,
                'profitable': order['passenger_price'] >= 500,
                'recommended_bid': order['recommended_price']}

    model.predict = quote_model
    timer.seconds = 4
    offer = svc.smart_offer()
    assert offer['order']['offered_price'] == 515 and offer['order']['profitable'] is True
    assert offer['order']['passenger_price'] == 450
    assert offer['speech_text'].startswith('Выгодный заказ')
    assert observed_prices == [515] and source_bytes(folder) == original


def test_profitability_drop_does_not_close_nearby_popup_or_reply_context(folder, tmp_path):
    svc, timer, model = build_service(folder, tmp_path, profitable=['3'])
    timer.seconds = 4
    svc.tick()
    before = svc.smart_offer()
    assert before['order']['profitable'] is True
    model.profitable.clear()
    timer.seconds = 5
    after = svc.smart_offer()
    assert after['id'] == before['id'] and after['order']['profitable'] is False
    assert not after['speech_text'].startswith('Выгодный заказ')
    assert svc.reply_context('007', before['reply_context_id']) == {'remaining_seconds': 29}
    # The pending audio reflects the real earlier positive decision, not a
    # fabricated new decision. Its quote and notification are still available.
    assert svc.speech_ready(before['utterance_id'])['allowed']


def test_new_recorded_driver_zone_replaces_distant_popup_and_cancels_pending_audio(folder, tmp_path):
    directional_city(folder)
    feed = rows(folder, 'feed_snapshots')
    feed.insert(1, ['shift-01', '007', at(5), '2', 15000, '001;2', '110;220'])
    write(folder, 'feed_snapshots', feed)
    original = source_bytes(folder)
    svc, timer, _ = build_service(folder, tmp_path)
    timer.seconds = 4
    svc.tick()
    old = svc.smart_offer()
    assert old['order']['order_id'] == '3' and old['origin_zone'] == '1'
    assert svc.speech_ready(old['utterance_id'])['allowed']
    timer.seconds = 5
    changed = svc.smart_offer()
    assert changed['order']['order_id'] == '4' and changed['origin_zone'] == '2'
    assert changed['remaining_seconds'] == 29
    assert not svc.speech_ready(old['utterance_id'])['allowed']
    with pytest.raises(RecordedShiftError):
        svc.reply_context('007', old['reply_context_id'])
    svc.tick()
    queued = svc.poll()['utterances']
    assert len(queued) == 1 and queued[0]['order_id'] == '4'
    assert [notice['order_id'] for notice in svc.runtime.snapshot()['notifications']] == ['3', '4']
    assert log_rows(svc) == [] and source_bytes(folder) == original


@pytest.mark.parametrize('transition', ['unchanged', 'disabled', 'distant', 'queued'])
def test_actual_spoken_utterance_reply_cannot_bypass_closed_notification_gate(folder, tmp_path, transition):
    feed = rows(folder, 'feed_snapshots')
    feed.insert(1, ['shift-01', '007', at(5), '6', 15000, '001;2', '110;220'])
    write(folder, 'feed_snapshots', feed)
    original = source_bytes(folder)
    svc, timer, _ = build_service(folder, tmp_path, profitable=['3'])
    if transition == 'queued':
        begin_trip(svc)
    timer.seconds = 4
    svc.tick()
    offer = svc.smart_offer()
    utterance_id = offer['utterance_id']
    assert utterance_id and not utterance_id.startswith('notification:')
    svc.speech_start(utterance_id, svc.wall_ms())
    timer.seconds = 4.1
    svc.speech_finish(utterance_id)
    timer.seconds = 4.2
    # This is the legacy binding to actual played speech, not the modal's
    # stable reply_context_id. The final ASR command can arrive after closure.
    svc.capture('legacy-spoken-reply', 'бери', 'бери', svc.wall_ms(), reply_utterance_id=utterance_id)
    if transition == 'disabled':
        svc.notifications_enabled = False
    elif transition == 'distant':
        timer.seconds = 5
        assert svc.runtime.snapshot()['driver_zone'] == '6'
    elif transition == 'queued':
        svc.perform('accept', '3', run_id=svc.runtime.run_id, event_id='already-queued',
                    notification_id=offer['notification_id'])
    initial_actions = svc.runtime.actions()
    initial_trips = svc.trips.snapshot()
    body = {'speech_event_id': 'legacy-spoken-reply', 'context': {
        'run_id': svc.runtime.run_id, 'reply_utterance_id': utterance_id}}
    if transition == 'unchanged':
        result = svc.command(body)
        assert result['status'] == 'accepted' and result['order_id'] == '3'
        assert len(svc.runtime.actions()) == len(initial_actions) + 1
    else:
        assert svc.smart_offer() is None
        with pytest.raises(RecordedShiftError, match='закрыто|заменено'):
            svc.command(body)
        assert svc.runtime.actions() == initial_actions
        assert svc.trips.snapshot() == initial_trips
    assert source_bytes(folder) == original
    spoken = [row for row in log_rows(svc) if row['speaker'] == 'assistant']
    assert len(spoken) == 1 and spoken[0]['order_id'] == '3'


def test_profitable_feed_cards_and_distant_notices_do_not_generate_synthetic_popups(folder, tmp_path):
    directional_city(folder)
    orders = rows(folder, 'orders')
    next(row for row in orders if row[0] == '3')[2] = '6'
    write(folder, 'orders', orders)
    original = source_bytes(folder)
    svc, timer, _ = build_service(folder, tmp_path, profitable=['001', '3', '4'])
    svc.tick()
    assert svc.poll()['utterances'] == []  # A feed order alone cannot become a smart event.
    timer.seconds = 4
    state = svc.runtime.snapshot()
    cards = [svc.card(order, state) for order in svc.feed_orders(state)]
    assert {card['order_id'] for card in cards if card.get('is_smart_notification')} == {'3', '4'}
    assert all(card['profitable'] for card in cards if card.get('is_smart_notification'))
    svc.tick()
    assert svc.smart_offer() is None and svc.poll()['utterances'] == []
    for notice in state['notifications']:
        with pytest.raises(RecordedShiftError):
            svc.reply_context('007', stable_context(svc, notice))
    assert svc.synthesizer.texts == [] and log_rows(svc) == []
    assert svc.runtime.snapshot() == state and source_bytes(folder) == original


def test_nearby_popup_still_obeys_original_ttl_disabled_toggle_and_queued_trip(folder, tmp_path):
    original = source_bytes(folder)
    svc, timer, _ = build_service(folder, tmp_path)
    begin_trip(svc)
    timer.seconds = 4
    before = svc.runtime.snapshot()
    svc.notifications_enabled = False
    svc.tick()
    assert svc.smart_offer() is None and svc.poll()['utterances'] == []
    svc.notifications_enabled = True
    offer = svc.smart_offer()
    assert offer['remaining_seconds'] == 30
    svc.perform('accept', '3', run_id=svc.runtime.run_id, event_id='queue-nearby',
                notification_id=offer['notification_id'])
    assert svc.trips.snapshot()['queued_order']['order_id'] == '3'
    assert svc.smart_offer() is None
    with pytest.raises(RecordedShiftError):
        svc.reply_context('007', offer['reply_context_id'])
    svc.tick()
    assert svc.poll()['utterances'] == [] and svc.runtime.snapshot() == before
    timer.seconds = 34
    assert svc.runtime.snapshot()['notifications'] == []
    assert svc.smart_offer() is None
    assert source_bytes(folder) == original and log_rows(svc) == []
