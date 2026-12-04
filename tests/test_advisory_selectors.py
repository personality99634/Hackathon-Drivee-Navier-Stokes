"""Read-only price questions bind to the exact captured card, never a fallback."""

import copy

import pytest

from driver_demand.backend.ui_commands import UiCommandRouter
from test_ui_command_api import api, plan, request, runtime
from test_recorded_shift import folder
from test_recorded_assistant import service, log_rows
from test_recorded_trips import advice_service, button
from test_recorded_profitability_display import quoted_service


@pytest.mark.parametrize(('selector', 'expected'), [
    ({'kind': 'ordinal', 'index': 2}, '101'),
    ({'kind': 'ordinal', 'index': 1}, '102'),
    ({'kind': 'ordinal', 'index': 1, 'profitable': True}, '101'),
    ({'kind': 'id', 'order_id': '102'}, '102'),
])
def test_city_advice_resolves_exact_frozen_target_without_mutation(api, selector, expected):
    api.router.command = {'status': 'assistant', 'selector': selector}
    before = api.runtime.engine.path.read_bytes()
    result = plan(api, selected_order_id='101')
    assert result['status'] == 'assistant' and result['order_id'] == expected
    assert result['target_explicit'] is True and result['action'] is None
    assert api.runtime.engine.path.read_bytes() == before


@pytest.mark.parametrize('selector', [
    {'kind': 'ordinal', 'index': 3}, {'kind': 'id', 'order_id': '999'},
    {'kind': 'ordinal', 'index': 2, 'profitable': True}, {'kind': 'next'},
])
def test_city_unknown_advice_target_never_uses_selected_card(api, selector):
    api.router.command = {'status': 'assistant', 'selector': selector}
    result = plan(api, selected_order_id='101')
    assert result['status'] == 'clarify' and result['order_id'] is None


def test_city_advice_rechecks_original_ordinal_if_taken_during_speech(api):
    api.router.command = {'status': 'assistant', 'selector': {'kind': 'ordinal', 'index': 1}}
    captured = request(api, selected_order_id='101')
    api.runtime.engine.claim('102', '9')
    result = api.client.post('/demo/voice-command', json=captured).json()
    assert result['status'] == 'clarify' and result['order_id'] is None
    api.router.command['selector']['index'] = 2
    remaining = api.client.post('/demo/voice-command', json=captured).json()
    assert remaining['status'] == 'assistant' and remaining['order_id'] == '101'


def test_city_advice_next_uses_captured_queue(api):
    api.runtime.engine.claim('101', '7', after_order_id='100')
    api.router.command = {'status': 'assistant', 'selector': {'kind': 'next'}}
    result = plan(api, driver='7', screen='trip', current_order_id='100', queued_order_id='101')
    assert result['status'] == 'assistant' and result['order_id'] == '101'
    unavailable = plan(api, driver='7', screen='trip', current_order_id='100', queued_order_id='999')
    assert unavailable['status'] == 'clarify'


@pytest.mark.parametrize(('text', 'target', 'price'), [
    ('Какую цену предложить второму заказу?', '2', 302),
    ('Какую цену предложить первому выгодному заказу?', '1', 301),
    ('Какую цену предложить заказу номер 3?', '3', 303),
])
def test_recorded_advice_uses_explicit_target_over_selected_card(advice_service, text, target, price):
    svc, _, _, context = advice_service
    result = button(svc, text, 'explicit-advice', **dict(context, selected_order_id='6'))
    assert result['status'] != 'clarify', result
    assert result['assistant_result']['action'] == 'bid'
    assert result['assistant_result']['order_id'] == target
    assert result['assistant_result']['recommended_price'] == price
    assert result['order_id'] == target and svc.runtime.actions() == []


def test_recorded_advice_frozen_ordinal_survives_feed_movement(advice_service):
    svc, timer, _, context = advice_service
    timer.seconds = 10
    before = copy.deepcopy(svc.runtime.snapshot()['feed'])
    vanished = button(svc, 'Какую цену предложить первому заказу?', 'gone-advice',
                      **dict(context, selected_order_id='6'))
    assert vanished['status'] == 'clarify' and vanished['assistant_result'] is None
    remaining = button(svc, 'Какую цену предложить второму заказу?', 'same-advice',
                       **dict(context, selected_order_id='6'))
    assert remaining['assistant_result']['order_id'] == '2'
    assert remaining['assistant_result']['recommended_price'] == 302
    assert svc.runtime.snapshot()['feed'] == before and svc.runtime.actions() == []


@pytest.mark.parametrize('text', [
    'Какую цену предложить заказу номер 999?',
    'Какую цену предложить седьмому заказу?',
    'Какую цену предложить следующему заказу?',
])
def test_recorded_unknown_advice_target_never_uses_selected_card(advice_service, text):
    svc, _, _, context = advice_service
    result = button(svc, text, 'unknown-advice', **dict(context, selected_order_id='1'))
    assert result['status'] == 'clarify' and result['assistant_result'] is None
    assert svc.runtime.actions() == []


def test_recorded_explicit_current_requires_captured_target(service):
    svc, _, _ = service
    result = button(svc, 'Какую цену предложить этому заказу?', 'missing-current', screen='orders')
    assert result['status'] == 'clarify' and result['assistant_result'] is None
    selected = button(svc, 'Какую цену предложить этому заказу?', 'selected-current',
                      screen='details', selected_order_id='001')
    assert selected['assistant_result']['order_id'] == '001'
    assert svc.runtime.actions() == []


def test_recorded_current_and_next_advice_do_not_rebind_to_other_trip(service):
    svc, timer, _ = service
    svc.perform('accept', '001', run_id=svc.runtime.run_id, event_id='active')
    timer.seconds = 4
    notice = svc.runtime.snapshot()['notifications'][0]
    svc.perform('accept', '3', run_id=svc.runtime.run_id, event_id='queued', notification_id=notice['id'])
    before = copy.deepcopy(svc.trips.snapshot())
    context = {'screen': 'trip', 'current_order_id': '001', 'queued_order_id': '3'}
    current = button(svc, 'Какую цену предложить этому заказу?', 'current-advice', **context)
    assert current['assistant_result']['order_id'] == '001'
    next_order = button(svc, 'Какую цену предложить следующему заказу?', 'next-advice', **context)
    assert next_order['assistant_result']['order_id'] == '3'
    assert next_order['assistant_result']['recommended_price'] == 500
    stale = button(svc, 'Какую цену предложить следующему заказу?', 'stale-next',
                   **dict(context, queued_order_id='old-order'))
    assert stale['status'] == 'clarify' and stale['assistant_result'] is None
    stale_current = button(svc, 'Какую цену предложить этому заказу?', 'stale-current',
                           **dict(context, current_order_id='old-order'))
    assert stale_current['status'] == 'clarify' and stale_current['assistant_result'] is None
    assert svc.trips.snapshot() == before


def test_recorded_advice_expired_snapshot_is_not_replaced(advice_service):
    svc, timer, _, context = advice_service
    timer.seconds = 120
    result = button(svc, 'Какую цену предложить второму заказу?', 'expired-advice',
                    **dict(context, selected_order_id='6'))
    assert result['status'] == 'clarify' and result['assistant_result'] is None


def test_recorded_advice_uses_frozen_notification_quote_not_feed(quoted_service):
    svc, timer, _, _, _ = quoted_service
    svc.router = UiCommandRouter()
    timer.seconds = 4
    state = svc.runtime.snapshot()
    notice = state['notifications'][0]
    card = svc.card(svc._notice_order(notice), state)
    snapshot = svc.issue_feed_view(state, [card])
    context = {'screen': 'orders', 'snapshot_id': snapshot,
               'orders': [{'order_id': card['order_id'], 'profitable': card['profitable']}]}
    result = button(svc, 'Какую цену предложить первому заказу?', 'notice-quote', **context)
    assert result['status'] != 'clarify'
    captured = svc.recommendations.context
    assert captured['selected_order_id'] == '1583650'
    selected = next(row for row in captured['orders'] if row['order_id'] == '1583650')
    assert selected['offered_price'] == 210
    assert selected['recorded_notification_id'] == notice['id']
    timer.seconds = 40  # A new wave exists, but it cannot replace the old quote.
    stale = button(svc, 'Какую цену предложить первому заказу?', 'stale-quote', **context)
    assert stale['status'] == 'clarify' and stale['assistant_result'] is None


def test_recorded_general_voice_advice_does_not_log_unrelated_notification(service):
    svc, timer, _ = service
    timer.seconds = 4
    assert svc.runtime.snapshot()['notifications']
    original = 'Эй, Драйви, выгодный район!'
    svc.capture('general-advice-voice', original, 'выгодный район', svc.wall_ms())
    result = svc.command({'speech_event_id': 'general-advice-voice',
        'context': {'run_id': svc.runtime.run_id, 'screen': 'orders'}})
    assert result['assistant_result']['action'] == 'waiting_zone'
    assert result['order_id'] is None
    rows = log_rows(svc)
    assert len(rows) == 1 and rows[0]['speaker'] == 'driver'
    assert rows[0]['text'] == original
    assert rows[0]['order_id'] == rows[0]['bid'] == ''
    assert svc.runtime.actions() == []
