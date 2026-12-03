"""Explicit demo trips, independent of the immutable CSV playback timeline."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import math
import threading

from .recorded_shift import RecordedShiftError


def price_value(value):
    if isinstance(value, bool):
        raise RecordedShiftError('Укажите корректную цену.')
    try:
        price = float(value)
    except (ValueError, TypeError) as exc:
        raise RecordedShiftError('Укажите корректную цену.') from exc
    if not math.isfinite(price) or not 0 < price <= 100000 or abs(price * 100-round(price * 100)) > 1e-7:
        raise RecordedShiftError('Цена должна быть от 0,01 до 100000 рублей.')
    return price


class RecordedTripLedger:
    """Only a driver's explicit accept/complete actions create demo revenue.

    Acceptance at a bid is simulated, never presented as a CSV passenger response.
    Active/queued orders retain the exact card seen at acceptance, even after
    the recorded feed moves on. No action moves the playback clock or driver.
    """

    def __init__(self, runtime):
        self.runtime = runtime
        self.lock = threading.RLock()
        self._run_id = None
        self.active = self.queued = None
        self.completed, self.bids, self.events, self.replies = [], [], [], {}

    def _state(self, run_id, *, allow_finished=False):
        state = self.runtime.snapshot()
        if not run_id or run_id != state['run_id'] or state['status'] not in (
                {'running', 'finished'} if allow_finished else {'running'}):
            raise RecordedShiftError('Запись не запущена, завершена или прогон изменился.')
        if self._run_id != run_id:
            self._run_id = run_id
            self.active = self.queued = None
            self.completed, self.bids, self.events, self.replies = [], [], [], {}
        return state

    def _retry(self, event_id, payload):
        if event_id in self.replies:
            old_payload, value = self.replies[event_id]
            if old_payload != payload:
                raise RecordedShiftError('event_id уже использован для другого действия.')
            return deepcopy(value)

    def _save(self, event_id, payload, value):
        self.replies[event_id] = (payload, deepcopy(value))
        return deepcopy(value)

    def contains(self, order_id):
        return any(row and row['order_id'] == order_id for row in [self.active, self.queued, *self.completed])

    @staticmethod
    def _estimate(card, start):
        duration = card.get('trip_duration_s', 0)
        distance = card.get('trip_distance_m', 0)
        pickup = card.get('pickup_m') or 0
        pickup_seconds = duration * pickup / distance if distance > 0 else 0
        end = datetime.fromisoformat(start) + timedelta(seconds=duration + pickup_seconds)
        return {'expected_done_ts': end.isoformat(sep=' ', timespec='milliseconds'),
                'estimated_completion': True, 'pickup_minutes': pickup_seconds / 60}

    def snapshot(self):
        with self.lock:
            return deepcopy({'active_order': self.active, 'queued_order': self.queued,
                             'completed_orders': self.completed, 'bids': self.bids, 'actions': self.events})

    def accept(self, card, *, event_id, run_id, allow_queue=False):
        return self._claim(card, event_id=event_id, run_id=run_id, allow_queue=allow_queue)

    def _claim(self, card, *, event_id, run_id, allow_queue=False, action='accept', price=None):
        with self.lock:
            state = self._state(run_id)
            order_id = card['order_id']
            payload = (action, order_id, price)
            retry = self._retry(event_id, payload)
            if retry is not None:
                return retry
            if self.contains(order_id):
                raise RecordedShiftError('Этот заказ уже принят или завершён в демонстрации.')
            if self.active and (not allow_queue or self.queued):
                raise RecordedShiftError('Сначала завершите текущую поездку. Следующий заказ можно взять из смарт-уведомления.')
            # Validate at mutation time, not only against a cached UI card.
            self.runtime.record_action(action, order_id, price, utterance_id=event_id, run_id=run_id)
            slot = 'queued' if self.active else 'accepted'
            value = deepcopy(card)
            if action == 'bid':
                value.update(offered_price=price, simulated_acceptance=True, passenger_accepted=None,
                             bid_price=price, source_offered_price=card['offered_price'])
            value.update(status=slot, source_kind='recorded_counterfactual', counterfactual=True,
                         accepted_price=value['offered_price'], accepted_ts=state['simulated_at'],
                         claimed_ts=state['simulated_at'], started_ts=state['simulated_at'] if not self.active else None,
                         assigned_driver_id=state['driver_id'], run_id=run_id,
                         accepted_real_ts=datetime.now(timezone.utc).isoformat())
            if not self.active:
                value.update(self._estimate(value, state['simulated_at']))
            if self.active:
                value['queue_after_order_id'] = self.active['order_id']
                self.queued = value
            else:
                self.active = value
            event = {'action': action, 'order_id': order_id, 'ts': state['simulated_at'],
                     'price': value['offered_price'], 'status': slot, 'counterfactual': True}
            result = {'status': slot, 'order': value, 'counterfactual': True}
            if action == 'bid':
                event.update(simulated_acceptance=True, passenger_accepted=None)
                self.bids.append(deepcopy(event))
                result.update(simulated_acceptance=True, passenger_accepted=None, price=price,
                              message='Принятие ставки смоделировано для демонстрации; ответа пассажира в CSV нет.')
            self.events.append(event)
            return self._save(event_id, payload, result)

    def bid(self, card, price, *, event_id, run_id, allow_queue=False):
        return self._claim(card, event_id=event_id, run_id=run_id, allow_queue=allow_queue,
                           action='bid', price=price_value(price))

    def complete(self, order_id, *, event_id, run_id):
        with self.lock:
            state = self._state(run_id, allow_finished=True)
            payload = ('complete', order_id)
            retry = self._retry(event_id, payload)
            if retry is not None:
                return retry
            if not self.active or self.active['order_id'] != order_id:
                raise RecordedShiftError('Это не текущая поездка водителя.')
            if state['status'] == 'running':
                self.runtime.record_action('complete', order_id, utterance_id=event_id, run_id=run_id)
            # After the recording ends, a manual completion still releases the
            # trip screen. The CSV time stays frozen; actual time is separate.
            done = deepcopy(self.active)
            done.update(status='completed', done_ts=state['simulated_at'],
                        completed_real_ts=datetime.now(timezone.utc).isoformat(),
                        fare=done['offered_price'], revenue=done['offered_price'])
            self.completed.append(done)
            self.active, self.queued = self.queued, None
            if self.active:
                self.active.update(status='accepted', started_ts=state['simulated_at'])
                self.active.update(self._estimate(self.active, state['simulated_at']))
            self.events.append({'action': 'complete', 'order_id': order_id, 'ts': state['simulated_at'],
                                'real_ts': done['completed_real_ts'], 'price': done['offered_price'],
                                'counterfactual': True})
            return self._save(event_id, payload, {'status': 'completed', 'completed_order': done,
                                                 'order': self.active, 'counterfactual': True})

    def income(self):
        with self.lock:
            rows = deepcopy(self.completed)
            groups = {}
            for row in rows:
                day = row['done_ts'][:10]
                groups.setdefault(day, []).append(row)
            total = sum(row['offered_price'] for row in rows)
            instant = self.runtime.snapshot()['simulated_at']
            today = instant[:10] if instant else None
            current = groups.get(today, [])
            return {'orders': rows, 'trips': current, 'date': today,
                'gross_revenue': sum(row['offered_price'] for row in current), 'completed_rides': len(current), 'days': [
                {'date': day, 'total': sum(row['offered_price'] for row in items), 'orders': items, 'trips': items}
                for day, items in sorted(groups.items(), reverse=True)],
                'total': total, 'revenue': total, 'completed_count': len(rows), 'available': True,
                'counterfactual': True, 'income_basis': 'gross_revenue',
                'message': 'Итог явных завершений демонстрационных поездок; это не доход из CSV.'}
