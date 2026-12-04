"""Feed cards are silent; explicit answers and nearby CSV notifications speak."""
import pytest

from driver_demand.backend.recorded_shift import RecordedShiftError
from test_recorded_assistant import service, log_rows
from test_recorded_recommendation_policy import build_service
from test_recorded_shift import folder
from test_recorded_smart_presentation import far_feed_zone


def test_profitable_feed_cards_without_live_notices_never_auto_narrate(service):
    svc, timer, _ = service
    for second in (0, 1, 3, 34, 35):
        timer.seconds = second
        svc.tick()
        state = svc.runtime.snapshot()
        cards = [svc.card(order, state) for order in svc.feed_orders(state)]
        assert cards and any(card['profitable'] for card in cards)
        assert svc.smart_offer() is None
        assert svc.poll()['utterances'] == []
    assert svc.synthesizer.texts == []
    assert log_rows(svc) == []


def test_nearby_feed_notification_has_its_own_reply_context(service):
    svc, timer, _ = service
    timer.seconds = 4
    notice = svc.runtime.snapshot()['notifications'][0]
    identity = 'notification:'+svc.runtime.run_id+':'+notice['id']
    assert svc.reply_context('007', identity)['remaining_seconds'] == 30
    assert svc.runtime.actions() == []


@pytest.mark.parametrize('text', ['Эй, драйви, в каком мы районе?', 'Эй, драйви, прими первый заказ'])
def test_explicit_voice_commands_keep_their_actual_spoken_response(service, text):
    svc, timer, _ = service
    state = svc.runtime.snapshot()
    cards = [svc.card(order, state) for order in svc.feed_orders(state)]
    token = svc.issue_feed_view(state, cards)
    svc.capture('explicit', text, text.replace('Эй, драйви, ', ''), svc.wall_ms())
    result = svc.command({'speech_event_id': 'explicit', 'context': {
        'run_id': svc.runtime.run_id, 'snapshot_id': token, 'screen': 'orders',
        'orders': svc.feed_views[token]['orders']}})
    assert result['ok']
    assert [row['speaker'] for row in log_rows(svc)] == ['driver']
    utterance = svc.utterances[result['utterance_id']]
    assert utterance['source'] == 'reply'
    assert svc.speech_ready(utterance['utterance_id'])['allowed']
    svc.speech_start(utterance['utterance_id'], svc.wall_ms())
    svc.speech_finish(utterance['utterance_id'])
    assert [row['speaker'] for row in log_rows(svc)] == ['driver', 'assistant']


def test_old_feed_queue_item_cannot_start_or_reopen_reply_context(service):
    svc, timer, _ = service
    stale = svc._enqueue('Бери заказ 001.', svc.runtime.snapshot(), order='001',
                         source='feed', action='recommend')
    assert not svc.speech_ready(stale['utterance_id'])['allowed']
    svc.tick()
    assert stale['cancelled']
    assert svc.poll()['utterances'] == []
    with pytest.raises(RecordedShiftError):
        svc.reply_context('007', stale['utterance_id'])
    assert log_rows(svc) == []


def test_finishing_trip_closes_popup_when_current_feed_zone_is_distant(folder, tmp_path):
    far_feed_zone(folder)
    svc, timer, _ = build_service(folder, tmp_path, profitable=['3'])
    svc.perform('accept', '001', run_id=svc.runtime.run_id, event_id='take')
    timer.seconds = 4
    svc.tick()
    offer = svc.smart_offer()
    utterance = svc.poll()['utterances'][0]
    assert utterance['source'] == 'notification'
    assert svc.speech_ready(utterance['utterance_id'])['allowed']
    svc.perform('complete', '001', run_id=svc.runtime.run_id, event_id='finish')
    assert svc.smart_offer() is None
    assert not svc.speech_ready(utterance['utterance_id'])['allowed']
    with pytest.raises(RecordedShiftError):
        svc.reply_context('007', offer['reply_context_id'])
    svc.tick()
    assert svc.poll()['utterances'] == []
    assert any(o.get('is_smart_notification') for o in svc.feed_orders(svc.runtime.snapshot()))
    assert log_rows(svc) == []


def test_late_playback_receipt_logs_actual_speech_but_cannot_reopen_distant_notice(folder, tmp_path):
    far_feed_zone(folder)
    svc, timer, _ = build_service(folder, tmp_path, profitable=['3'])
    svc.perform('accept', '001', run_id=svc.runtime.run_id, event_id='take')
    timer.seconds = 4
    svc.tick()
    spoken = svc.poll()['utterances'][0]
    svc.speech_start(spoken['utterance_id'], svc.wall_ms())
    svc.perform('complete', '001', run_id=svc.runtime.run_id, event_id='finish')
    svc.speech_finish(spoken['utterance_id'])
    assert len(log_rows(svc)) == 1
    assert log_rows(svc)[0]['action'] == 'recommend'
    with pytest.raises(RecordedShiftError):
        svc.reply_context('007', spoken['utterance_id'])
    svc.tick()
    assert svc.poll()['utterances'] == [] and svc.smart_offer() is None
