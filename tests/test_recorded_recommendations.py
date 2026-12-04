import json

import pytest

from driver_demand.backend.recorded_recommendations import RecordedRecommendations
from test_recorded_shift import folder, runtime, rows, write


class Model:
    manifest = {'pickup_estimator': {'pickup_intercept_s': 60, 'pickup_seconds_per_m': .12}}


def priors(tmp_path, cutoff='2025-12-09 00:00:00'):
    path = tmp_path / 'prior.json'
    value = {'schema_version': 1, 'known_through': cutoff, 'rates': [
        {'zone': zone, 'hour': hour, 'orders_per_hour': 10, 'orders_per_driver_hour': 3,
         'trip_minutes': 10, 'mean_price': price}
        for zone, price in [('1', 200), ('2', 500)] for hour in range(24)]}
    path.write_text(json.dumps(value), encoding='utf-8')
    return path


def service(folder, tmp_path, cutoff='2025-12-09 00:00:00'):
    rt, timer = runtime(folder)
    rt.start()
    return RecordedRecommendations(rt, Model(), priors(tmp_path, cutoff)), rt, timer


def test_district_uses_past_priors_and_real_csv_kilometres(folder, tmp_path):
    svc, rt, _ = service(folder, tmp_path)
    answer = svc.answer('где выгодный район', rt.snapshot())
    assert answer['recommended_zone'] == '2'
    assert answer['alternatives'][0]['travel_minutes'] == 7.5
    assert answer['alternatives'][0]['estimated_revenue_next_hour'] == 875
    assert answer['known_through'] < answer['as_of']


def test_future_prior_is_rejected_even_when_explicitly_configured(folder, tmp_path):
    svc, rt, _ = service(folder, tmp_path, '2025-12-10 12:00:00')
    assert svc.prior is None
    result = svc.answer('где выгодный район', rt.snapshot())
    assert result['available'] is False
    assert 'recommended_zone' not in result


def test_future_orders_and_unobserved_orders_never_influence_advice(folder, tmp_path):
    svc, rt, _ = service(folder, tmp_path)
    before = svc.answer('где выгодный район', rt.snapshot())
    csv = rows(folder, 'orders')
    for row in csv:
        if row[0] != '001':
            row[6] = 999999
    write(folder, 'orders', csv)
    other, other_rt, _ = service(folder, tmp_path)
    assert other.answer('где выгодный район', other_rt.snapshot()) == before


def test_plan_only_uses_historical_hours_and_does_not_move_clock(folder, tmp_path):
    svc, rt, timer = service(folder, tmp_path)
    timer.seconds = 5
    before = rt.snapshot()
    answer = svc.answer('составь план смены', before)
    assert answer['available']
    assert answer['suggested_start'] >= before['simulated_at']
    assert len(answer['breaks']) == 1
    assert answer['starting_zone'] == '2'
    assert rt.snapshot() == before


def test_after_dropoff_origin_is_trip_destination_not_teleported_driver(folder, tmp_path):
    svc, rt, _ = service(folder, tmp_path)
    answer = svc.answer('куда после высадки', rt.snapshot(), {'active_order': {'to_zone': '2'}})
    assert answer['action'] == 'after_dropoff'
    assert answer['alternatives'][0]['travel_minutes'] == 0
    assert rt.snapshot()['driver_zone'] == '1'


def test_after_dropoff_uses_estimated_arrival_hour_without_reading_future_events(folder, tmp_path):
    svc, rt, _ = service(folder, tmp_path)
    for row in svc.prior['rates']:
        if row['hour'] == 13 and row['zone'] == '1':
            row['mean_price'] = 9999
    result = svc.answer('куда после высадки', rt.snapshot(),
                        {'active_order': {'to_zone': '2', 'expected_done_ts': '2025-12-10 13:15:00'}})
    assert result['recommended_zone'] == '1'
    assert result['forecast_for'] == '2025-12-10 13:15:00'
    assert rt.snapshot()['elapsed_seconds'] == 0


def test_break_discloses_short_fragment_not_five_hour_shift(folder, tmp_path):
    svc, rt, timer = service(folder, tmp_path)
    timer.seconds = 300
    result = svc.answer('пора ли сделать перерыв', rt.snapshot())
    assert result['activity']['active_minutes'] == 5
    assert result['activity']['full_shift_unknown']
    assert not result['should_break']
    assert svc.answer('я устал', rt.snapshot())['should_break']


def test_report_counts_only_explicit_demo_completions(folder, tmp_path):
    svc, rt, _ = service(folder, tmp_path)
    context = {'active_order': {'accepted_price': 999}, 'queued_order': {'accepted_price': 888},
               'completed_orders': [{'accepted_price': 250}, {'accepted_price': 300},
                                    {'accepted_price': 800, 'done_ts': '2025-12-09 23:59:59'}]}
    result = svc.answer('сколько я заработал', rt.snapshot(), context)
    assert result['completed_rides'] == 2
    assert result['gross_revenue'] == 550
    assert result['report_basis'] == 'explicit_demo_completions'
    assert result['modeled_extra_opportunity_vs_staying'] is None


def test_orders_and_bid_use_visible_cards_not_future_catalogue(folder, tmp_path):
    svc, rt, _ = service(folder, tmp_path)
    order = {**rt.snapshot()['feed']['orders'][0], 'ai_recommended_price': 300,
             'offered_price': 250, 'profitable': True,
             'profitability': {'probability': .8, 'estimated_gross_per_hour': 1000}}
    context = {'orders': [order], 'selected_order_id': '001'}
    result = svc.answer('покажи выгодные заказы', rt.snapshot(), context)
    assert [o['order_id'] for o in result['orders']] == ['001']
    bid = svc.answer('какую цену предложить', rt.snapshot(), context)
    assert bid['recommended_price'] == 300 and bid['order_id'] == '001'
    context['selected_order_id'] = '5'
    assert svc.answer('какую цену предложить', rt.snapshot(), context)['available'] is False
    assert not rt.actions()


@pytest.mark.parametrize('action', ['waiting_zone', 'shift_plan', 'orders', 'bid', 'after_dropoff', 'break', 'daily_report'])
def test_explicit_read_only_buttons_do_not_need_semantic_encoder(folder, tmp_path, action):
    svc, rt, _ = service(folder, tmp_path)
    result = svc.answer('', rt.snapshot(), {'requested_action': action})
    assert result['action'] == action


@pytest.mark.parametrize(('text', 'expected'), [
    ('Куда переехать, чтобы заработать больше?', 'waiting_zone'),
    ('Составь план смены с одним перерывом', 'shift_plan'),
    ('Сколько выгодных заказов рядом?', 'orders'),
    ('Покажи выгодные заказы в районе', 'orders'),
    ('Сколько заказов я выполнил сегодня?', 'daily_report'),
])
def test_read_only_goal_is_not_overridden_by_an_incidental_word(folder, tmp_path, text, expected):
    svc, rt, _ = service(folder, tmp_path)
    assert svc.answer(text, rt.snapshot())['action'] == expected


def test_recorded_advice_honors_shared_semantic_ambiguity_before_keyword_fallback(folder, tmp_path):
    class AmbiguousRouter:
        def route(self, text):
            return {'status': 'ambiguous', 'action': None, 'candidates': []}
    svc, rt, _ = service(folder, tmp_path)
    svc.router = AmbiguousRouter()
    # A substring such as "устал" is not authority to replace uncertainty.
    result = svc.answer('Я устал, но хочу понять, куда переехать', rt.snapshot())
    assert result['action'] == 'clarify'


def test_recorded_advice_retains_simple_fallback_when_model_unavailable(folder, tmp_path):
    from driver_demand.backend.embedding import EmbeddingUnavailable
    class OfflineRouter:
        def route(self, text):
            raise EmbeddingUnavailable('offline')
    svc, rt, _ = service(folder, tmp_path)
    svc.router = OfflineRouter()
    assert svc.answer('Я устал', rt.snapshot())['action'] == 'break'


@pytest.mark.parametrize(('text', 'expected'), [
    ('Выгодный район', 'waiting_zone'),
    ('Выгодные районы', 'waiting_zone'),
    ('Выгодный район после высадки', 'after_dropoff'),
    ('Покажи лучшие районы после высадки', 'after_dropoff'),
    ('Выгодный заказ', 'orders'),
    ('План смены', 'shift_plan'),
    ('Когда выйти и закончить?', 'shift_plan'),
    ('Ставка AI', 'bid'),
    ('Перерыв', 'break'),
    ('Итоги смены', 'daily_report'),
])
def test_short_feature_names_reach_all_seven_read_only_functions(folder, tmp_path, text, expected):
    class NoRouter:
        def route(self, _):
            raise AssertionError('Explicit feature name must not need model inference')
    svc, rt, _ = service(folder, tmp_path)
    svc.router = NoRouter()
    before = rt.snapshot()
    result = svc.answer(text, before, {'active_order': {'to_zone': '2'}})
    assert result['action'] == expected
    assert rt.snapshot() == before
    assert rt.actions() == []


def test_prior_builder_excludes_later_prices_and_outcomes(tmp_path):
    from scripts.build_recorded_priors import build
    source = tmp_path / 'csv'
    source.mkdir()
    (source / 'zone_demand.csv').write_text(
        'zone,slot_start,orders,avg_passenger_price,drivers_in_feed\n'
        '1,2025-12-01 23:45:00,2,200,4\n'
        '1,2025-12-02 00:00:00,999,999999,1\n', encoding='utf-8')
    (source / 'orders.csv').write_text(
        'from_zone,created_ts,trip_duration_s,status,final_price\n'
        '1,2025-12-01 23:50:00,600,done,999999\n'
        '1,2025-12-02 00:00:00,999999,cancelled,999999\n', encoding='utf-8')
    paths = build(source, tmp_path / 'out')
    value = json.loads(paths[0].read_text())
    assert value['known_through'] == '2025-12-02 00:00:00'
    assert value['rates'] == [{'zone': '1', 'hour': 23, 'orders_per_hour': 2,
                              'orders_per_driver_hour': 2, 'mean_price': 200, 'trip_minutes': 10}]
