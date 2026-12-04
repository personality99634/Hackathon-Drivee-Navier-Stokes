"""Visible smart quotes drive their estimate without changing the CSV feed."""

from concurrent.futures import Future

import pytest

from driver_demand.backend.recorded_assistant import RecordedAssistant
from test_recorded_shift import at, runtime, write


class QuoteModel:
    manifest = {'model_id': 'quote-regression'}

    def __init__(self):
        self.observed = []

    def predict(self, order, context, *, at):
        self.observed.append((dict(order), dict(context), at))
        price = order['passenger_price']
        return {'probability': price / 1000, 'profitable': price >= 200,
                'recommended_bid': order['recommended_price'],
                'estimated_gross_per_hour': price * 4}

    def predict_many(self, orders, contexts, *, at):
        return [self.predict(order, context, at=at) for order, context in zip(orders, contexts)]


class Speech:
    def __init__(self, path):
        self.path = path

    def submit(self, text):
        future = Future()
        future.set_result(self.path)
        return future


class Router:
    def route(self, text):
        return {'status': 'assistant'}


class Recommendations:
    def __init__(self):
        self.context = None

    def answer(self, text, state, context):
        self.context = context
        return {'action': 'orders', 'orders': context['orders'], 'speech_text': 'Orders.'}


@pytest.fixture
def quoted_service(tmp_path):
    folder = tmp_path / 'final_shift'
    folder.mkdir()
    write(folder, 'feed_snapshots', [
        ['shift', '7', at(0), '1', 15000, '1583650', '858'],
        ['shift', '7', at(20), '1', 15000, '', ''],
        ['shift', '7', at(60), '1', 15000, '', ''],
    ])
    write(folder, 'smart_notifications', [
        ['shift', '7', '1583650', at(4), '1', 210, 858, 1],
        ['shift', '7', '1583650', at(40), '1', 310, 858, 2],
    ])
    write(folder, 'orders', [
        ['1583650', at(-1), '1', '2', 2000, 300, 160, 160],
    ])
    write(folder, 'zone_distances', [['1', '2', 2]])
    rt, timer = runtime(folder)
    model, recommendations = QuoteModel(), Recommendations()
    assistant = RecordedAssistant(rt, model, Speech(tmp_path / 'speech.wav'), tmp_path / 'logs',
                                 router=Router(), recommendations=recommendations,
                                 wall_ms=lambda: timer.wall().timestamp() * 1000)
    assistant.start()
    return assistant, timer, model, recommendations, folder


def notification_card(assistant, state=None):
    state = state or assistant.runtime.snapshot()
    order = next((order for order in assistant.feed_orders(state)
                  if order.get('is_smart_notification')), None)
    return assistant.card(order, state) if order else None


@pytest.mark.parametrize('batch_first', [False, True])
def test_smart_quote_is_scored_without_replacing_feed_cache(quoted_service, batch_first):
    assistant, timer, model, _, folder = quoted_service
    original_files = {p.name: p.read_bytes() for p in folder.iterdir()}
    timer.seconds = 3
    before = assistant.runtime.snapshot()
    feed_order = before['feed']['orders'][0]
    if batch_first:
        assistant.prime([feed_order], before)
    assert assistant.card(feed_order, before)['profitable'] is False
    assert assistant.smart_offer(before) is None
    assert [o['passenger_price'] for o, _, _ in model.observed] == [160]

    # Same cache time bucket, order, feed timestamp and pickup; only quote differs.
    timer.seconds = 4
    state = assistant.runtime.snapshot()
    smart = notification_card(assistant, state)
    assert assistant.smart_offer(state)['order'] == smart  # Nearby notices use the same quote in both views.
    assert smart['offered_price'] == 210
    assert smart['passenger_price'] == 160
    assert smart['profitable'] is True
    assert smart['profitability']['estimated_gross_per_hour'] == 840
    assert model.observed[-1][0]['passenger_price'] == 210
    assert model.observed[-1][1]['pickup_m'] == 858
    feed = assistant.card(state['feed']['orders'][0], state)
    assert feed['offered_price'] == 160
    assert feed['profitable'] is False
    assert feed['profitability']['estimated_gross_per_hour'] == 640
    assert len(model.observed) == 2
    assert state['notifications'][0]['order']['passenger_price'] == 160
    assert 'offered_price' not in state['notifications'][0]['order']
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == original_files


def test_batch_keeps_distinct_known_quotes_and_single_prediction_reuses_them(quoted_service):
    assistant, timer, model, _, _ = quoted_service
    timer.seconds = 4
    state = assistant.runtime.snapshot()
    feed = state['feed']['orders'][0]
    quoted = dict(feed, offered_price=state['notifications'][0]['price'])
    assistant.prime([quoted, feed], state)
    assert [o['passenger_price'] for o, _, _ in model.observed] == [210, 160]
    assert notification_card(assistant, state)['profitable'] is True
    assert assistant.card(feed, state)['profitable'] is False
    assert len(model.observed) == 2


def test_future_notification_price_is_unavailable_until_delivery(quoted_service):
    assistant, timer, model, _, _ = quoted_service
    timer.seconds = 3
    assert assistant.smart_offer() is None
    assert model.observed == []
    timer.seconds = 4
    assert notification_card(assistant)['offered_price'] == 210
    timer.seconds = 39
    assert notification_card(assistant) is None
    assert {o['passenger_price'] for o, _, _ in model.observed} == {210}
    timer.seconds = 40
    card = notification_card(assistant)
    assert card['offered_price'] == 310
    assert card['profitability']['estimated_gross_per_hour'] == 1240
    assert [o['passenger_price'] for o, _, _ in model.observed] == [210, 310]
    assert card['passenger_price'] == 160


@pytest.mark.parametrize('seconds,select_notice,expected', [(4, False, 210), (4, True, 210), (20, False, 210)])
def test_advice_context_uses_the_selected_source_quote(quoted_service, seconds, select_notice, expected):
    assistant, timer, _, recommendations, _ = quoted_service
    timer.seconds = seconds
    state = assistant.runtime.snapshot()
    context = {'run_id': state['run_id']}
    if select_notice:
        context['notification_id'] = state['notifications'][0]['id']
    assistant.command({'source': 'button', 'event_id': 'advice', 'text': 'Orders',
                       'requested_action': 'orders', 'context': context})
    card = recommendations.context['orders'][0]
    assert card['offered_price'] == expected
    assert card['passenger_price'] == 160
    assert card['profitability']['estimated_gross_per_hour'] == expected * 4


def test_accepted_smart_card_preserves_estimate_for_its_quote(quoted_service):
    assistant, timer, _, _, _ = quoted_service
    timer.seconds = 4
    state = assistant.runtime.snapshot()
    assistant.perform('accept', '1583650', run_id=state['run_id'], event_id='accept-smart',
                      notification_id=state['notifications'][0]['id'])
    card = assistant.trips.snapshot()['active_order']
    assert card['offered_price'] == 210
    assert card['passenger_price'] == 160
    assert card['profitability']['estimated_gross_per_hour'] == 840


def test_missing_offer_falls_back_to_csv_price_and_model_copy_excludes_outcomes(quoted_service):
    assistant, _, model, _, _ = quoted_service
    state = assistant.runtime.snapshot()
    order = dict(state['feed']['orders'][0], offered_price=None, status='completed', final_price=999)
    card = assistant.card(order, state)
    assert card['offered_price'] == 160
    observed = model.observed[-1][0]
    assert observed['passenger_price'] == 160
    assert not {'status', 'final_price', 'offered_price'} & observed.keys()
    assert order['offered_price'] is None
    assert order['final_price'] == 999
