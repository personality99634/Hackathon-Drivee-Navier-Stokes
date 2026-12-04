"""CSV notification cards coexist with nearby popups in the feed and during trips."""

import pytest

from driver_demand.backend.recorded_shift import RecordedShiftError
from test_recorded_assistant import log_rows
from test_recorded_recommendation_policy import build_service, policy_client, source_bytes, stable_context
from test_recorded_shift import at, folder, rows, write


def distinct_notification_price(folder):
    notices = rows(folder, 'smart_notifications')
    notices[0][5] = 515  # The observed notification quote differs from orders.csv.
    write(folder, 'smart_notifications', notices)


def far_feed_zone(folder):
    feed = rows(folder, 'feed_snapshots')
    feed[0][3] = '3'
    write(folder, 'feed_snapshots', feed)
    notices = rows(folder, 'smart_notifications')
    notices[0][4] = '3'
    write(folder, 'smart_notifications', notices)


def accept_primary(svc):
    return svc.perform('accept', '001', run_id=svc.runtime.run_id, event_id='primary-trip')


def frozen(payload):
    return [{'order_id': row['order_id'], 'profitable': row['profitable']} for row in payload['orders']]


def assert_rejected(operation):
    try:
        value = operation()
    except RecordedShiftError:
        return
    assert value.get('status') not in {'ok', 'accepted', 'queued'}


def test_outside_trip_notification_is_feed_card_with_independent_profitability_badge(folder, tmp_path):
    distinct_notification_price(folder)
    original = source_bytes(folder)
    with policy_client(folder, tmp_path, profitable=['001']) as (client, headers, svc, timer):
        timer.seconds = 4
        payload = client.get('/demo/orders', headers=headers).json()
        assert [row['order_id'] for row in payload['orders']] == ['001', '3']
        assert payload['available_count'] == 2
        ordinary, smart = payload['orders']
        assert ordinary['profitable'] is True and not ordinary.get('is_smart_notification', False)
        assert smart['is_smart_notification'] is True and smart['profitable'] is False
        assert smart['offered_price'] == 515
        raw = svc.runtime.snapshot()
        assert [row['order_id'] for row in raw['feed']['orders']] == ['001']
        assert [row['order_id'] for row in raw['notifications']] == ['3']
        assert smart['recorded_notification_id'] == raw['notifications'][0]['id']
        offer = client.get('/demo/smart-offer', headers=headers).json()['offer']
        assert offer['context_kind'] == 'feed' and offer['origin_zone'] == '1'
        assert offer['order'] == smart
        assert svc.reply_context('007', stable_context(svc, raw['notifications'][0]))['remaining_seconds'] == 30
        assert source_bytes(folder) == original


def test_union_deduplicates_by_order_and_reverts_to_feed_quote_after_notification_expiry(folder, tmp_path):
    distinct_notification_price(folder)
    with policy_client(folder, tmp_path, profitable=['3']) as (client, headers, svc, timer):
        timer.seconds = 20
        before = client.get('/demo/orders', headers=headers).json()
        assert [row['order_id'] for row in before['orders']] == ['3', '001']
        assert before['available_count'] == 2
        card = before['orders'][0]
        assert card['is_smart_notification'] is True and card['offered_price'] == 515
        timer.seconds = 34
        after = client.get('/demo/orders', headers=headers).json()
        assert [row['order_id'] for row in after['orders']] == ['3', '001']
        assert not after['orders'][0].get('is_smart_notification', False)
        assert after['orders'][0]['offered_price'] == 450
        assert not after['orders'][0].get('recorded_notification_id')
        # Same CSV feed timestamp, same order IDs and profitability flags;
        # the source quote changed, so the frozen view identity must change.
        assert before['snapshot_id'] != after['snapshot_id']


def test_notification_only_card_disappears_at_exact_csv_expiration(folder, tmp_path):
    feed = rows(folder, 'feed_snapshots')
    feed[2][5:] = ['', '']
    write(folder, 'feed_snapshots', feed)
    with policy_client(folder, tmp_path) as (client, headers, svc, timer):
        timer.seconds = 33.999
        payload = client.get('/demo/orders', headers=headers).json()
        assert [row['order_id'] for row in payload['orders']] == ['3']
        timer.seconds = 34
        payload = client.get('/demo/orders', headers=headers).json()
        assert payload['orders'] == [] and payload['available_count'] == 0
        assert svc.smart_offer() is None


@pytest.mark.parametrize('action, price', [('accept', None), ('bid', 620)])
def test_notification_only_feed_card_accepts_and_bids_with_recorded_quote(folder, tmp_path, action, price):
    distinct_notification_price(folder)
    original = source_bytes(folder)
    with policy_client(folder, tmp_path) as (client, headers, svc, timer):
        timer.seconds = 4
        card = next(row for row in client.get('/demo/orders', headers=headers).json()['orders'] if row['order_id'] == '3')
        body = {'run_id': svc.runtime.run_id, 'event_id': 'claim-notification-card',
                'notification_id': card['recorded_notification_id']}
        if price is not None:
            body['price'] = price
        response = client.post('/demo/orders/3/'+action, headers=headers, json=body)
        response.raise_for_status()
        assert response.json()['status'] == 'accepted'
        trip = svc.trips.snapshot()['active_order']
        assert trip['order_id'] == '3'
        assert trip['accepted_price'] == (515 if price is None else price)
        if price is not None:
            assert trip['source_offered_price'] == 515
        assert svc.runtime.actions()[0]['action'] == action
        assert [row['order_id'] for row in svc.runtime.snapshot()['notifications']] == ['3']
        assert source_bytes(folder) == original


def test_frozen_ordinal_notification_only_card_accepts_visible_first_at_notification_quote(folder, tmp_path):
    distinct_notification_price(folder)
    with policy_client(folder, tmp_path, profitable=['3']) as (client, headers, svc, timer):
        timer.seconds = 4
        payload = client.get('/demo/orders', headers=headers).json()
        assert [row['order_id'] for row in payload['orders']] == ['3', '001']
        svc.capture('ordinal-smart', 'прими первый заказ', 'прими первый заказ', svc.wall_ms())
        response = client.post('/demo/recorded/command', headers=headers, json={
            'speech_event_id': 'ordinal-smart', 'context': {'run_id': svc.runtime.run_id,
                'screen': 'orders', 'snapshot_id': payload['snapshot_id'], 'orders': frozen(payload)}})
        response.raise_for_status()
        assert response.json()['status'] == 'accepted' and response.json()['order_id'] == '3'
        assert svc.trips.snapshot()['active_order']['accepted_price'] == 515
        driver = [row for row in log_rows(svc) if row['speaker'] == 'driver']
        assert driver[-1]['order_id'] == '3'


def test_old_notification_ordinal_cannot_fall_back_to_same_order_in_feed_after_ttl(folder, tmp_path):
    distinct_notification_price(folder)
    with policy_client(folder, tmp_path, profitable=['3']) as (client, headers, svc, timer):
        timer.seconds = 20
        old = client.get('/demo/orders', headers=headers).json()
        timer.seconds = 35
        new = client.get('/demo/orders', headers=headers).json()
        assert [row['order_id'] for row in old['orders']] == [row['order_id'] for row in new['orders']]
        svc.capture('expired-source', 'прими первый заказ', 'прими первый заказ', svc.wall_ms())
        assert_rejected(lambda: svc.command({'speech_event_id': 'expired-source', 'context': {
            'run_id': svc.runtime.run_id, 'screen': 'orders', 'snapshot_id': old['snapshot_id'], 'orders': frozen(old)}}))
        assert svc.runtime.actions() == []
        assert svc.trips.snapshot()['active_order'] is None


def test_frozen_raw_feed_ordinal_keeps_its_quote_when_new_notification_arrives(folder, tmp_path):
    notices = rows(folder, 'smart_notifications')
    notices[0][3], notices[0][5] = at(24), 515
    write(folder, 'smart_notifications', notices)
    with policy_client(folder, tmp_path, profitable=['3']) as (client, headers, svc, timer):
        timer.seconds = 20
        shown = client.get('/demo/orders', headers=headers).json()
        assert shown['orders'][0]['order_id'] == '3'
        assert shown['orders'][0]['offered_price'] == 450
        assert not shown['orders'][0].get('recorded_notification_id')
        timer.seconds = 25
        refreshed = client.get('/demo/orders', headers=headers).json()
        assert refreshed['orders'][0]['offered_price'] == 515
        assert refreshed['orders'][0]['recorded_notification_id']
        assert refreshed['snapshot_id'] != shown['snapshot_id']
        text = 'прими первый заказ'
        svc.capture('original-feed-quote', text, text, svc.wall_ms())
        response = client.post('/demo/recorded/command', headers=headers, json={
            'speech_event_id': 'original-feed-quote', 'context': {'run_id': svc.runtime.run_id,
                'screen': 'orders', 'snapshot_id': shown['snapshot_id'], 'orders': frozen(shown)}})
        response.raise_for_status()
        assert response.json()['status'] == 'accepted'
        active = svc.trips.snapshot()['active_order']
        assert active['order_id'] == '3' and active['accepted_price'] == 450


def test_expired_notification_button_source_cannot_fall_back_to_visible_feed_order(folder, tmp_path):
    with policy_client(folder, tmp_path) as (client, headers, svc, timer):
        timer.seconds = 20
        card = next(row for row in client.get('/demo/orders', headers=headers).json()['orders'] if row['order_id'] == '3')
        timer.seconds = 35
        response = client.post('/demo/orders/3/accept', headers=headers, json={
            'run_id': svc.runtime.run_id, 'event_id': 'expired-notification-card',
            'notification_id': card['recorded_notification_id']})
        assert response.status_code == 409
        assert svc.runtime.actions() == []


def test_nearby_notice_with_free_next_trip_slot_gets_modal_and_stable_reply_context(folder, tmp_path):
    svc, timer, _ = build_service(folder, tmp_path, profitable=['3'])
    accept_primary(svc)
    timer.seconds = 4
    raw = svc.runtime.snapshot()
    offer = svc.smart_offer()
    assert offer['order']['order_id'] == '3' and offer['order']['profitable'] is True
    assert svc.reply_context('007', offer['reply_context_id'])['remaining_seconds'] == pytest.approx(30)
    svc.perform('accept', '3', run_id=svc.runtime.run_id, event_id='queue-trip', notification_id=offer['notification_id'])
    assert svc.trips.snapshot()['queued_order']['order_id'] == '3'
    assert svc.smart_offer() is None
    with pytest.raises(RecordedShiftError):
        svc.reply_context('007', offer['reply_context_id'])
    assert svc.runtime.snapshot()['notifications'] == raw['notifications']


def test_completing_trip_retains_notice_if_also_near_current_feed_zone(folder, tmp_path):
    svc, timer, _ = build_service(folder, tmp_path, profitable=['3'])
    accept_primary(svc)
    timer.seconds = 4
    offer = svc.smart_offer()
    svc.perform('complete', '001', run_id=svc.runtime.run_id, event_id='finish-primary')
    assert svc.trips.snapshot()['active_order'] is None
    remaining = svc.smart_offer()
    assert remaining['id'] == offer['id'] and remaining['context_kind'] == 'feed'
    assert remaining['origin_zone'] == '1' and remaining['current_order_id'] is None
    assert svc.reply_context('007', offer['reply_context_id'])['remaining_seconds'] == 30
    assert [row['order_id'] for row in svc.runtime.snapshot()['notifications']] == ['3']


def test_distant_feed_notice_becomes_nearby_after_trip_destination_changes_origin(folder, tmp_path):
    far_feed_zone(folder)
    svc, timer, _ = build_service(folder, tmp_path, profitable=['3'])
    timer.seconds = 4
    svc.tick()
    assert svc.poll()['utterances'] == []
    assert svc.smart_offer() is None and svc.synthesizer.texts == []
    with pytest.raises(RecordedShiftError):
        svc.reply_context('007', stable_context(svc, svc.runtime.snapshot()['notifications'][0]))
    accept_primary(svc)
    svc.tick()
    offer = svc.smart_offer()
    assert offer['order']['order_id'] == '3'
    queued = svc.poll()['utterances']
    assert len(queued) == 1 and queued[0]['source'] == 'notification'
    assert offer['utterance_id'] == queued[0]['utterance_id']
    assert log_rows(svc) == []


def test_pending_modal_audio_is_invalidated_immediately_when_trip_ends(folder, tmp_path):
    far_feed_zone(folder)
    svc, timer, _ = build_service(folder, tmp_path, profitable=['3'])
    accept_primary(svc)
    timer.seconds = 4
    svc.tick()
    offer = svc.smart_offer()
    identity = offer['utterance_id']
    assert svc.speech_ready(identity)['allowed']
    svc.perform('complete', '001', run_id=svc.runtime.run_id, event_id='finish-before-audio')
    assert svc.smart_offer() is None
    assert not svc.speech_ready(identity)['allowed']  # No stale modal narration in the feed.
    svc.tick()
    queued = svc.poll()['utterances']
    assert queued == []
    assert log_rows(svc) == []


def test_exact_mode_retains_raw_feed_while_nearby_csv_notification_opens(folder, tmp_path):
    with policy_client(folder, tmp_path, profitable=['001', '3'], feed_order='recorded_exact') as (client, headers, svc, timer):
        timer.seconds = 4
        payload = client.get('/demo/orders', headers=headers).json()
        assert [row['order_id'] for row in payload['orders']] == ['001']
        assert payload['available_count'] == 1 and payload['presentation'] == 'recorded_feed'
        assert not payload['orders'][0].get('is_smart_notification', False)
        assert [row['order_id'] for row in svc.runtime.snapshot()['notifications']] == ['3']
        svc.tick()
        queued = svc.poll()['utterances']
        assert len(queued) == 1 and queued[0]['source'] == 'notification' and queued[0]['order_id'] == '3'
        assert svc.smart_offer()['context_kind'] == 'feed'


def test_explicit_id_voice_accepts_the_displayed_notification_quote(folder, tmp_path):
    distinct_notification_price(folder)
    with policy_client(folder, tmp_path, profitable=['3']) as (client, headers, svc, timer):
        timer.seconds = 4
        payload = client.get('/demo/orders', headers=headers).json()
        text = 'прими заказ номер 3'
        svc.capture('explicit-smart', text, text, svc.wall_ms())
        response = client.post('/demo/recorded/command', headers=headers, json={
            'speech_event_id': 'explicit-smart', 'context': {'run_id': svc.runtime.run_id,
                'screen': 'orders', 'snapshot_id': payload['snapshot_id'], 'orders': frozen(payload)}})
        response.raise_for_status()
        assert response.json()['status'] == 'accepted'
        assert svc.trips.snapshot()['active_order']['order_id'] == '3'
        assert svc.trips.snapshot()['active_order']['accepted_price'] == 515


def test_explicit_voice_answer_still_plays_in_silent_feed(folder, tmp_path):
    with policy_client(folder, tmp_path, profitable=['001']) as (client, headers, svc, timer):
        timer.seconds = 1
        svc.tick()
        assert svc.poll()['utterances'] == []
        text = 'открой первый заказ'
        payload = client.get('/demo/orders', headers=headers).json()
        svc.capture('open-details', text, text, svc.wall_ms())
        response = client.post('/demo/recorded/command', headers=headers, json={
            'speech_event_id': 'open-details', 'context': {'run_id': svc.runtime.run_id,
                'screen': 'orders', 'snapshot_id': payload['snapshot_id'], 'orders': frozen(payload)}})
        response.raise_for_status()
        assert response.json()['ui_action'] == 'open_details'
        queued = svc.poll()['utterances']
        assert len(queued) == 1 and queued[0]['source'] == 'reply'
        assert svc.speech_ready(queued[0]['utterance_id'])['allowed']
        assert svc.trips.snapshot()['active_order'] is None
