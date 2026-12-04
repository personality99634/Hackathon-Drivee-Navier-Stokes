"""Read-only advice from historical priors and the observed prefix of a replay.

This module never opens the city database or the replay's private future rows.
Historical rates are a transparent fallback for a recording older than the city
forecast checkpoint. They are estimates, not the outcome of the recorded shift.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import re

from .intent_router import default_router
from .embedding import EmbeddingUnavailable
from .advice_commands import explicit_advice_action


ACTIONS = {'waiting_zone', 'shift_plan', 'orders', 'bid', 'after_dropoff', 'break', 'daily_report'}
PRIOR_DIR = Path(__file__).resolve().parents[2] / 'artifacts' / 'recorded-priors'


def number(value, default=0.0):
    try:
        value = float(value)
        return value if math.isfinite(value) else default
    except (TypeError, ValueError):
        return default


def stamp(value):
    return value.isoformat(sep=' ', timespec='seconds')


class RecordedRecommendations:
    def __init__(self, runtime, model, prior_path=None, *, router=None):
        self.runtime, self.model = runtime, model
        self.router = router
        self.prior = None
        start = datetime.fromisoformat(runtime.metadata['start_at'])
        candidates = [Path(prior_path)] if prior_path else list(PRIOR_DIR.glob('*.json'))
        for path in candidates:
            try:
                value = json.loads(path.read_text(encoding='utf-8'))
                cutoff = datetime.fromisoformat(value['known_through'])
                if value.get('schema_version') != 1 or cutoff >= start:
                    continue
                if self.prior is None or value['known_through'] > self.prior['known_through']:
                    self.prior = value
            except (OSError, ValueError, KeyError, TypeError):
                continue

    def _action(self, text, context):
        requested = context.get('requested_action')
        if requested in ACTIONS:
            return requested, None
        named = explicit_advice_action(text)
        if named:
            return named, None
        try:
            routing = (self.router or default_router()).route(text)
        except (EmbeddingUnavailable, RuntimeError, ValueError):
            routing = None
        if routing is not None:
            # Use the same intent boundary as the city assistant. Incidental
            # words (a break inside a shift plan, earnings in a zone question)
            # must not override a semantic result or an ambiguity refusal.
            return routing.get('action') if routing.get('status') == 'matched' else None, routing
        clean = text.lower().replace('ё', 'е')
        # Clear read-only phrases still work if the encoder is unavailable.
        # A requested plan can contain a break; looking for more earnings does
        # not mean a retrospective report. Specific goals precede broad nouns.
        if re.search(r'план.*смен|начать.*работ|начать.*смен|выйти на линию|заканчивать работ', clean):
            return 'shift_plan', None
        if re.search(r'перерыв|отдох|устал|передох|пообед', clean):
            return 'break', None
        if re.search(r'после (?:высадки|поездки|доставки|завершения)|когда (?:высажу|закончу|довезу)', clean):
            return 'after_dropoff', None
        if re.search(r'(?:какую|подбери|посоветуй).*ставк|сколько поставить|какую цену', clean):
            return 'bid', None
        if re.search(r'выгодн\w*\s+район|где.*(?:ждать|спрос)|куда переехать|где.*встать', clean):
            return 'waiting_zone', None
        if re.search(r'(?:выгодн|прибыльн)\w*\s+заказ|какой заказ стоит', clean):
            return 'orders', None
        if re.search(r'итог|сколько.*заработал|сколько.*(?:сделал|выполнил|завершил)|отчет.*д[ен]|сегодняшний заработок', clean):
            return 'daily_report', None
        return None, None

    def _travel(self, origin, destination):
        if origin is None or destination is None:
            return None
        if str(origin) == str(destination):
            return 0.0
        distance = self.runtime.distance(str(origin), str(destination))
        if distance is None:
            return None
        estimator = getattr(self.model, 'manifest', {}).get('pickup_estimator', {})
        # The default is explicitly a fallback, not measured street navigation.
        return (number(estimator.get('pickup_intercept_s'), 60) +
                number(distance) * 1000 * number(estimator.get('pickup_seconds_per_m'), .2)) / 60

    def _options(self, state, origin, hour=None):
        at = datetime.fromisoformat(state['simulated_at'])
        hour = at.hour if hour is None else hour
        if not self.prior or self.prior['known_through'] >= stamp(at):
            return []
        options = []
        for row in self.prior['rates']:
            if row['hour'] != hour:
                continue
            travel = self._travel(origin, row['zone'])
            if travel is None or travel >= 60:
                continue
            # Renewal estimate: a driver alternates waiting and a typical trip.
            arrivals = max(0, number(row['orders_per_driver_hour']))
            trip_hours = max(1, number(row['trip_minutes'])) / 60
            trips = arrivals / (1 + arrivals * trip_hours)
            revenue = trips * number(row['mean_price']) * (1 - travel / 60)
            options.append({'zone': row['zone'], 'travel_minutes': round(travel, 1),
                            'estimated_revenue_next_hour': round(revenue),
                            'stationary_revenue_per_hour': round(trips * number(row['mean_price'])),
                            'historical_orders_per_hour': row['orders_per_hour'],
                            'basis': 'historical_zone_hour_rates',
                            'known_through': self.prior['known_through']})
        return sorted(options, key=lambda x: (-x['estimated_revenue_next_hour'], x['travel_minutes'], x['zone']))

    def answer(self, text, state, context=None):
        context = context or {}
        if not state.get('simulated_at'):
            return {'action': 'clarify', 'available': False, 'speech_text': 'Запустите прогон.'}
        action, routing = self._action(text, context)
        if action not in ACTIONS:
            return {'action': 'clarify', 'available': False, 'routing': routing or {},
                    'speech_text': 'Уточните запрос.'}
        result = {'action': action, 'available': True, 'income_basis': 'gross_revenue',
                  'as_of': state['simulated_at'], 'counterfactual': True,
                  'limitations': ['Советы используют только уже известные данные. Запись CSV не меняется.']}
        if routing:
            result['routing'] = routing
        orders = list(context.get('orders') or [])
        active = context.get('active_order') or {}
        if action in {'waiting_zone', 'after_dropoff'}:
            origin = (context.get('dropoff_zone') or active.get('to_zone')) if action == 'after_dropoff' else state.get('driver_zone')
            if origin is None:
                result.update(available=False, speech_text='Укажите район высадки.' if action == 'after_dropoff' else 'Район пока неизвестен.')
                return result
            forecast_at = datetime.fromisoformat(state['simulated_at'])
            if action == 'after_dropoff' and active.get('expected_done_ts'):
                try:
                    forecast_at = max(forecast_at, datetime.fromisoformat(active['expected_done_ts']))
                except (TypeError, ValueError):
                    pass
            options = self._options(state, origin, forecast_at.hour)
            result['forecast_for'] = stamp(forecast_at)
            if options and options[0]['estimated_revenue_next_hour'] > 0:
                best = options[0]
                result.update(recommended_zone=best['zone'], alternatives=options[:4],
                              speech_text=f"Район {best['zone']}, около {best['estimated_revenue_next_hour']} рублей в час.",
                              estimate_basis='historical_zone_hour_rates', known_through=self.prior['known_through'])
                result['limitations'].append('Историческая оценка района и часа: текущей сводки всего города в записи нет. Время переезда оценено по расстояниям CSV.')
                if action == 'after_dropoff':
                    result['limitations'].append('Районы сравниваются от точки Б для расчётного времени высадки по информации на момент запроса, без чтения будущих событий.')
            else:
                visible = [o for o in orders if o.get('profitable') and self._travel(origin, o.get('from_zone')) is not None]
                visible.sort(key=lambda o: self._travel(origin, o['from_zone']))
                if visible:
                    zone = visible[0]['from_zone']
                    result.update(recommended_zone=zone, alternatives=[],
                                  speech_text=f'Район {zone}, есть выгодный заказ.', estimate_basis='visible_orders')
                else:
                    result.update(available=False, speech_text='Данных по районам пока мало.')
            return result
        if action == 'shift_plan':
            now = datetime.fromisoformat(state['simulated_at'])
            start = now.replace(minute=0, second=0, microsecond=0)
            if start < now:
                start += timedelta(hours=1)
            options = []
            hourly_options = {hour: self._options(state, state.get('driver_zone'), hour) for hour in range(24)}
            for offset in range(24):
                begin = start + timedelta(hours=offset)
                hourly = [hourly_options[(begin.hour + h) % 24] for h in range(8)]
                if any(not rows for rows in hourly):
                    continue
                # Stay in one starting zone; avoid imaginary hourly teleportation.
                for zone in {row['zone'] for row in hourly[0]}:
                    rates = [next((r['estimated_revenue_next_hour' if i == 0 else 'stationary_revenue_per_hour']
                                   for r in rows if r['zone'] == zone), 0) for i, rows in enumerate(hourly)]
                    gross = sum(rates) - .5 * rates[4]
                    options.append((gross, -offset, zone, begin))
            if not options:
                result.update(available=False, speech_text='Данных для плана пока мало.')
            else:
                gross, _, zone, begin = max(options, key=lambda row: (row[0], row[1]))
                finish = begin + timedelta(hours=8)
                pause = begin + timedelta(hours=4)
                day = 'Завтра с' if begin.date() > now.date() else 'С'
                end_day = ' следующего дня' if finish.date() != begin.date() else ''
                result.update(suggested_start=stamp(begin), suggested_finish=stamp(finish), starting_zone=zone,
                              estimated_revenue=round(gross), breaks=[{'start': stamp(pause), 'end': stamp(pause+timedelta(minutes=30))}],
                              speech_text=f'{day} {begin:%H:%M} до {finish:%H:%M}{end_day}. Один перерыв.',
                              known_through=self.prior['known_through'])
                result['limitations'].append('Сравнены восьмичасовые смены в ближайшие сутки по прошлым часовым ставкам районов, с перерывом 30 минут. Запись продолжается без паузы.')
            return result
        if action == 'break':
            minutes = max(0, number(state.get('elapsed_seconds')) / 60)
            tired = bool(re.search(r'устал|хочу отдох|нужен отдых', text.lower()))
            due = minutes >= 240 or tired
            count = round(minutes / 60) if minutes >= 60 else round(minutes)
            period = 'часов' if minutes >= 60 else 'минут'
            speech = ('Да, отдохните после поездки.' if active else 'Да, отдохните.') if tired else (
                f'Да, в записи уже {count} {period}.' if due else f'В записи пока {count} {period}.')
            result.update(should_break=due, break_minutes=30 if due else 0, speech_text=speech,
                          activity={'active_minutes': minutes, 'continuous_active_minutes': minutes,
                                    'basis': 'observed_recording_elapsed', 'full_shift_unknown': True})
            result['limitations'].append('Известна длительность открытого фрагмента, а не работа до него. Перерыв — совет; часы и события записи продолжаются.')
            return result
        if action == 'daily_report':
            day = state['simulated_at'][:10]
            completed = [row for row in (context.get('completed_orders') or [])
                         if not row.get('done_ts') or str(row['done_ts'])[:10] == day]
            total = sum(number(o.get('accepted_price', o.get('offered_price', o.get('passenger_price')))) for o in completed)
            result.update(completed_rides=len(completed), gross_revenue=round(total, 2),
                          modeled_extra_opportunity_vs_staying=None, report_basis='explicit_demo_completions', date=day,
                          speech_text=f'Заказов: {len(completed)}, выручка {round(total)} рублей.')
            result['limitations'].append('Учитываются только явно завершённые вами демонстрационные поездки. Фактических исходов и итоговых цен в final_shift нет.')
            return result
        if action == 'orders':
            profitable = [o for o in orders if o.get('profitable')]
            profitable.sort(key=lambda o: -number((o.get('profitability') or {}).get('probability')))
            rows = []
            for order in profitable:
                prediction = order.get('profitability') or {}
                rows.append({**order, 'estimated_revenue': order.get('offered_price', order.get('passenger_price')),
                             'estimated_revenue_per_busy_hour': prediction.get('estimated_gross_per_hour')})
            result.update(orders=rows, speech_text=f'Выгодных заказов: {len(rows)}.' if rows else 'Выгодных заказов пока нет.')
            return result
        selected = str(context.get('selected_order_id') or context.get('order_id') or '')
        order = next((o for o in orders if str(o['order_id']) == selected), None)
        if order is None:
            result.update(available=False, speech_text='Выберите заказ.')
            return result
        price = number(order.get('ai_recommended_price'), number(order.get('recommended_price'), number(order.get('passenger_price'))))
        result.update(order_id=selected, recommended_price=price, minimum_economic_price=None,
                      bid_source=(order.get('profitability') or {}).get('bid_source', 'known_csv_price'),
                      speech_text=f'Предлагаю {price:g} рублей.')
        result['limitations'].append('Ставка взята из уже известной рекомендации CSV. Постоянного номера пассажира и вероятности принятия в записи нет.')
        return result
