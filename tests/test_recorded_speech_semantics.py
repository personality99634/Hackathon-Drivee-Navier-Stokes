"""Transcript attribution, independent of actions and synthesized playback."""
import pytest

from driver_demand.backend.recorded_speech_semantics import (
    explicit_order_ids, referenced_order_ids, spoken_bid, spoken_order_ids,
)
from test_recorded_assistant import service, log_rows
from test_recorded_shift import folder


@pytest.mark.parametrize('text,planned,expected', [
    ('Ставлю 200 рублей.', 200, 200), ('Ставлю 200', 200, 200),
    ('Ставлю двести', 200, 200), ('Ставлю 200', 2000, None),
    ('Ставлю 200', 250, None), ('Предлагаю 200,50 рублей.', 200.5, 200.5),
    ('Район 1, подача 500 метров. Ставь 300 рублей.', 300, 300),
    ('Район 1, подача 500 метров.', 300, None),
    ('Ставь', 300, None), ('Ставлю 200 рублей.', None, None),
    ('Вы заработали 200 рублей.', 200, None), ('Из района 1 в 2, 200 рублей.', 200, None),
    ('Принять за 200 рублей.', 200, None), ('Не ставлю 200 рублей.', 200, None),
    ('Например, ставь 200 рублей.', 200, None), ('Ставлю 200 или 300 рублей.', 200, None),
])
def test_stake_requires_spoken_proposal_verb_and_entire_planned_amount(text, planned, expected):
    assert spoken_bid(text, planned) == expected


def test_explicit_references_preserve_zeros_and_are_not_fares_or_ordinals():
    text = 'Что лучше, заказ номер 001 или заказ номер 2?'
    assert explicit_order_ids(text) == ['001', '2']
    assert spoken_order_ids('Что лучше, заказ номер 001', ['001', '2']) == ['001']
    assert explicit_order_ids('Цена заказа 200 рублей, заказ 2-й, до заказа 3 минуты') == []


def test_ordinal_references_use_frozen_view_and_filter_without_mutating():
    visible = [{'order_id': '002', 'profitable': False}, {'order_id': '001', 'profitable': True},
               {'order_id': '03', 'profitable': True}]
    assert referenced_order_ids('Первый выгодный заказ или третий заказ?', {'002', '001', '03'},
                                visible=visible) == ['001', '03']
    assert referenced_order_ids('Заказ номер 4 или заказ номер 001?', {'001'}, visible=visible) == ['001']


def voice(svc, text, context=None, identity='semantic-event'):
    svc.capture(identity, text, text, svc.wall_ms())
    return svc.command({'source': 'voice', 'speech_event_id': identity,
                        'context': {'run_id': svc.runtime.run_id, **(context or {})}})


def test_trip_information_tags_driver_and_assistant_without_turning_fare_into_bid(service):
    svc, timer, _ = service
    timer.seconds = 1
    svc.perform('accept', '001', run_id=svc.runtime.run_id, event_id='accept')
    result = voice(svc, 'Сколько осталось до завершения поездки?', {'screen': 'trip', 'current_order_id': '001'})
    assert result['order_id'] == '001'
    row = log_rows(svc)[0]
    assert row['order_id'] == '001' and row['bid'] == ''
    utterance = svc.utterances[result['utterance_id']]
    assert utterance['order_ids'] == ['001'] and utterance['bid'] is None
    svc.speech_start(result['utterance_id'], svc.wall_ms())
    svc.speech_finish(result['utterance_id'])
    assert log_rows(svc)[1]['order_id'] == '001' and log_rows(svc)[1]['bid'] == ''


def test_failed_bid_keeps_driver_stake_but_assistant_never_says_it(service):
    svc, timer, _ = service
    timer.seconds = 1
    svc.perform('accept', '001', run_id=svc.runtime.run_id, event_id='accepted-already')
    result = voice(svc, 'Ставь 200 рублей', {'selected_order_id': '001'})
    assert result['status'] == 'clarify'
    assert log_rows(svc)[0]['bid'] == '200'
    assert svc.utterances[result['utterance_id']]['bid'] is None
    svc.speech_start(result['utterance_id'], svc.wall_ms())
    svc.speech_finish(result['utterance_id'])
    assert log_rows(svc)[1]['bid'] == ''


def test_short_skip_reply_keeps_order_context_for_both_speakers(service):
    svc, timer, _ = service
    timer.seconds = 1
    result = voice(svc, 'Пропусти', {'selected_order_id': '001'})
    assert result['status'] == 'skipped'
    svc.speech_start(result['utterance_id'], svc.wall_ms())
    svc.speech_finish(result['utterance_id'])
    assert [(row['speaker'], row['order_id'], row['bid']) for row in log_rows(svc)] == [
        ('driver', '001', ''), ('assistant', '001', ''),
    ]


def test_busy_trip_refusal_refers_to_active_trip_not_unsuccessful_bid_target(service):
    svc, timer, _ = service
    timer.seconds = 6
    svc.perform('accept', '001', run_id=svc.runtime.run_id, event_id='active-trip')
    result = voice(svc, 'Предложи заказу номер 2 200 рублей')
    assert result['status'] == 'clarify'
    assert result['text'].startswith('Сначала завершите текущую поездку')
    svc.speech_start(result['utterance_id'], svc.wall_ms())
    svc.speech_finish(result['utterance_id'])
    assert [(row['speaker'], row['order_id'], row['bid']) for row in log_rows(svc)] == [
        ('driver', '2', '200'), ('assistant', '001', ''),
    ]


def test_ambiguous_multiple_explicit_references_are_logged_without_action(service):
    svc, timer, _ = service
    timer.seconds = 6
    text = 'Что лучше, заказ номер 001 или заказ номер 2?'
    result = voice(svc, text)
    assert result['status'] == 'clarify'
    assert svc.runtime.actions() == []
    rows = log_rows(svc)
    assert [row['order_id'] for row in rows] == ['001', '2']
    assert all(row['text'] == text and row['bid'] == '' for row in rows)
    # Its generic example ('прими первый заказ') is not about either real order.
    assert svc.utterances[result['utterance_id']]['order_ids'] == []


def test_unsubmitted_raw_reference_uses_original_time_not_later_csv_knowledge(service):
    svc, timer, _ = service
    timer.seconds = 1
    spoken_at = svc.wall_ms()
    timer.seconds = 6
    svc.capture('late-asr', 'Заказ номер 001 или заказ номер 2', None, spoken_at)
    assert [row['order_id'] for row in log_rows(svc)] == ['001']
    assert svc.runtime.actions() == []


def test_delayed_unsubmitted_command_flush_retains_multiple_exact_ids(service):
    svc, timer, _ = service
    timer.seconds = 6
    svc.capture('abandoned', 'Заказ номер 001 или заказ номер 2', 'Заказ номер 001 или заказ номер 2', svc.wall_ms())
    assert log_rows(svc) == []
    timer.seconds = 22
    svc.tick()
    rows = [row for row in log_rows(svc) if row['speaker'] == 'driver']
    assert [row['order_id'] for row in rows] == ['001', '2']
    assert svc.runtime.actions() == []


def test_ambiguous_ordinal_mentions_use_issued_frozen_view_not_csv_order(service):
    svc, timer, _ = service
    timer.seconds = 6
    state = svc.runtime.snapshot()
    frozen = [{'order_id': '2', 'profitable': False}, {'order_id': '001', 'profitable': True}]
    token = svc.issue_feed_view(state, frozen)
    result = voice(svc, 'Первый заказ или второй заказ?',
                   {'screen': 'orders', 'snapshot_id': token, 'orders': frozen})
    assert result['status'] == 'clarify'
    assert [row['order_id'] for row in log_rows(svc)] == ['2', '001']
    assert svc.runtime.actions() == []
