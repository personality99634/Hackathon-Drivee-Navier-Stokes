"""Assistant for a causal recording. No city store or future-trained predictors."""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from pathlib import Path
import threading
import time
import uuid

from .recorded_shift import RecordedShiftError, RecordedSpeechLog
from .recorded_trip import RecordedTripLedger, price_value
from .smart_commands import parse_smart_reply
from .smart_speech import smart_offer_speech
from .recorded_speech_semantics import referenced_order_ids, reply_about_order, spoken_bid
from .ui_commands import default_ui_router


def epoch_ms():
    return time.time() * 1000


def money(value):
    return format(float(value), '.2f').rstrip('0').rstrip('.')


class RecordedAssistant:
    FEED_REPLY_SECONDS = 8

    def __init__(self, runtime, model, synthesizer, output, *, router=None, wall_ms=epoch_ms, recommendations=None,
                 feed_order='profitable_first'):
        if feed_order not in {'profitable_first', 'recorded_exact'}:
            raise ValueError('Unknown feed_order')
        self.feed_order = feed_order
        self.runtime, self.model, self.synthesizer = runtime, model, synthesizer
        self.output = Path(output)
        self.router = router or default_ui_router()
        self.wall_ms = wall_ms
        self.lock = threading.RLock()
        self.utterances, self.predictions = OrderedDict(), OrderedDict()
        self.spoken, self.responses, self.speech_events = set(), {}, {}
        self.speech_fragments = set()
        self.latest_spoken = None
        self.log = None
        self.error = None
        self.trips = RecordedTripLedger(runtime)
        self.notifications_enabled = True
        self.dismissed_notices = set()
        self.action_responses = {}
        self.advice_views = OrderedDict()
        self.feed_views = OrderedDict()
        if recommendations is None:
            from .recorded_recommendations import RecordedRecommendations
            recommendations = RecordedRecommendations(runtime, model)
        self.recommendations = recommendations

    def start(self):
        with self.lock:
            state = self.runtime.start()
            if self.log is None:
                self.log = RecordedSpeechLog(self.output / state['run_id'] / 'log.csv',
                    csv_now=lambda: self.runtime.snapshot()['simulated_at'],
                    real_now=lambda: datetime.fromtimestamp(self.wall_ms()/1000, timezone.utc))
            return state

    def snapshot_id(self, state):
        value = [state['run_id'], state['feed']['ts'],
                 [row['order_id'] for row in state['feed']['orders']]]
        return hashlib.sha256(json.dumps(value).encode()).hexdigest()[:24]

    def _issue_advice_view(self, result, state):
        """Freeze the five cards actually rendered by the advice sheet."""
        now = state['elapsed_seconds']
        for token, view in list(self.advice_views.items()):
            if view['run_id'] != state['run_id'] or now >= view['expires_elapsed']:
                del self.advice_views[token]
        lifetime = min(120.0, max(0.0, state['remaining_seconds']))
        token = uuid.uuid4().hex
        expires_ms = self.wall_ms() + lifetime * 1000
        self.advice_views[token] = {
            'run_id': state['run_id'], 'expires_elapsed': now + lifetime,
            'issued_elapsed': now,
            'orders': [{'order_id': str(row['order_id']), 'profitable': bool(row.get('profitable'))}
                       for row in result.get('orders', [])[:5]],
            'sources': {str(row['order_id']): row.get('recorded_notification_id')
                        for row in result.get('orders', [])[:5]},
        }
        while len(self.advice_views) > 128:
            self.advice_views.popitem(last=False)
        return dict(result, advice_view_id=token, advice_view_expires_epoch_ms=expires_ms)

    def issue_feed_view(self, state, cards):
        frozen = [{'order_id': row['order_id'], 'profitable': bool(row.get('profitable'))} for row in cards]
        sources = {row['order_id']: row.get('recorded_notification_id') for row in cards}
        token = hashlib.sha256(json.dumps([state['run_id'], state['feed']['ts'], frozen, sources]).encode()).hexdigest()[:32]
        self.feed_views[token] = {'run_id': state['run_id'], 'orders': frozen,
                                 'sources': sources,
                                 'issued_elapsed': state['elapsed_seconds'],
                                 'expires_elapsed': state['elapsed_seconds'] + min(120, state['remaining_seconds'])}
        self.feed_views.move_to_end(token)
        for key, view in list(self.feed_views.items()):
            if view['run_id'] != state['run_id'] or state['elapsed_seconds'] >= view['expires_elapsed']:
                del self.feed_views[key]
        while len(self.feed_views) > 256:
            self.feed_views.popitem(last=False)
        return token

    @staticmethod
    def _offered_price(order):
        price = order.get('offered_price')
        return order['passenger_price'] if price is None else price

    @classmethod
    def _prediction_order(cls, order):
        # A visible notification may quote a different price from orders.csv.
        # Score that quote without changing the source order or passing outcomes.
        value = {key: order[key] for key in (
            'order_id', 'passenger_price', 'recommended_price', 'trip_distance_m',
            'trip_duration_s', 'from_zone', 'to_zone', 'created_ts', 'pickup_m') if key in order}
        value['passenger_price'] = cls._offered_price(order)
        return value

    @classmethod
    def _prediction_key(cls, order, state):
        return (order['order_id'], state['feed']['ts'], order.get('pickup_m'),
                cls._offered_price(order), int(state['elapsed_seconds'] // 5))

    @staticmethod
    def _notice_order(notice):
        return dict(notice['order'], offered_price=notice['price'], recorded_notification_id=notice['id'],
                    is_smart_notification=True, notification_expires_at=notice['expires_at'])

    def feed_orders(self, state):
        """Display live notifications as cards without changing the CSV feed."""
        if self.feed_order == 'recorded_exact':
            return list(state['feed']['orders'])
        rows = OrderedDict((o['order_id'], o) for o in state['feed']['orders'])
        notices = {}
        for notice in state['notifications']:
            notices.setdefault(notice['order_id'], notice)
        for identity, notice in notices.items():
            # One displayed card uses one exact quote, wave and expiry. Frozen
            # voice ordinals retain that source even if the same ID stays in CSV.
            rows[identity] = self._notice_order(notice)
        return list(rows.values())

    def prediction(self, order, state):
        # A decision is frozen at the causal observation, never later outcomes.
        key = self._prediction_key(order, state)
        if key not in self.predictions:
            context = self.runtime.history_context(state['simulated_at'])
            context.update(driver_zone=state['driver_zone'], pickup_m=order.get('pickup_m'))
            self.predictions[key] = self.model.predict(self._prediction_order(order), context, at=state['simulated_at'])
            while len(self.predictions) > 2048:
                self.predictions.popitem(last=False)
        return self.predictions[key]

    def prime(self, orders, state):
        missing, keys = [], []
        for order in orders:
            key = self._prediction_key(order, state)
            if key not in self.predictions and key not in keys:
                keys.append(key)
                missing.append(self._prediction_order(order))
        if missing and hasattr(self.model, 'predict_many'):
            history = self.runtime.history_context(state['simulated_at'])
            contexts = [dict(history, driver_zone=state['driver_zone'], pickup_m=o.get('pickup_m')) for o in missing]
            values = self.model.predict_many(missing, contexts, at=state['simulated_at'])
            self.predictions.update(zip(keys, values))
            while len(self.predictions) > 2048:
                self.predictions.popitem(last=False)

    def card(self, order, state):
        prediction = self.prediction(order, state)
        at = datetime.fromisoformat(state['simulated_at'])
        age = max(0, (at-datetime.fromisoformat(order['created_ts'])).total_seconds())
        pickup = order.get('pickup_m')
        return {**order, 'status': 'open', 'source': 'recorded_csv',
            'passenger_name': '№ ' + order['order_id'], 'passenger_id': None,
            'from_address': f"Район {order['from_zone']} (Якутск)",
            'to_address': f"Район {order['to_zone']} (Якутск)",
            'from_label': f"Район {order['from_zone']} (Якутск)",
            'to_label': f"Район {order['to_zone']} (Якутск)",
            'description': 'Заказ из записи смены', 'comment': 'Заказ из записи смены',
            'offered_price': self._offered_price(order), 'ai_recommended_price': prediction['recommended_bid'],
            'profitable': prediction['profitable'], 'profitability': prediction,
            'pickup_km': pickup / 1000 if pickup is not None else None,
            'distance_km': order['trip_distance_m'] / 1000,
            'trip_distance_km': order['trip_distance_m'] / 1000, 'trip_minutes': order['trip_duration_s']/60,
            'waiting_seconds': age, 'age_seconds': age, 'income_basis': 'gross_revenue',
            'run_id': state['run_id']}

    def session(self, state=None):
        state = state or self.runtime.snapshot()
        trips = self.trips.snapshot()
        active, queued = trips['active_order'], trips['queued_order']
        return {'mode': 'recorded_shift', 'scenario': 'recorded_shift', 'simulation': True,
            'recorded_state': state, 'run_id': state['run_id'], 'driver_id': state['driver_id'],
            'display_name': 'Водитель '+state['driver_id'], 'role': 'Запись смены · 1×',
            'zone': state['driver_zone'], 'status': 'on_trip' if active else 'available',
            'active_order_id': active['order_id'] if active else None,
            'queued_order_id': queued['order_id'] if queued else None,
            'notifications_enabled': self.notifications_enabled, 'income_basis': 'gross_revenue',
            'simulated_at': state['simulated_at'], 'shift_active_minutes': state['elapsed_seconds']/60,
            'counterfactual': True,
            'model_warning': self.model.manifest.get('warning') or 'Поездки и итог явных действий учитываются отдельно от CSV.'}

    def trip_snapshot(self, state=None):
        with self.lock:
            state = state or self.runtime.snapshot()
            trips = self.trips.snapshot()
            return {'session': self.session(state), 'order': trips['active_order'],
                    'queued_order': trips['queued_order'], 'run_id': state['run_id'], 'counterfactual': True}

    def _active_notice(self, state):
        trips = self.trips.snapshot()
        if (not self.notifications_enabled or state['status'] != 'running'
                or trips['queued_order'] is not None):
            return None
        origin = trips['active_order']['to_zone'] if trips['active_order'] else state['driver_zone']
        nearby = self.runtime.nearby_zones(origin)
        # Match the map's CSV links. Profitability affects the badge and speech,
        # never delivery. The recording, its timestamps and quotes stay intact.
        return next((notice for notice in state['notifications']
                     if notice['id'] not in self.dismissed_notices
                     and not self.trips.contains(notice['order_id'])
                     and notice['order']['from_zone'] in nearby), None)

    @staticmethod
    def _notice_text(notice, prediction=None):
        order = notice['order']
        prediction = prediction or {}
        return smart_offer_speech(order['from_zone'], order['to_zone'], notice['price'], notice.get('pickup_m'),
                                  profitable=prediction.get('profitable') is True,
                                  recommended_bid=prediction.get('recommended_bid'))

    @staticmethod
    def _recommendation_text(order, prediction):
        return smart_offer_speech(order['from_zone'], order['to_zone'], RecordedAssistant._offered_price(order),
                                  order.get('pickup_m'), profitable=prediction.get('profitable') is True,
                                  recommended_bid=prediction.get('recommended_bid'))

    def _notification_reply(self, identity, state, *, require_active=True):
        """A visible modal is a reply context even if no narration was needed."""
        notice = next((n for n in state['notifications']
                       if identity == 'notification:'+state['run_id']+':'+n['id']), None)
        active = self._active_notice(state) if require_active else notice
        if not notice or not active or active['id'] != notice['id']:
            raise RecordedShiftError('Смарт-уведомление истекло или показан другой заказ.')
        return notice

    def smart_offer(self, state=None):
        with self.lock:
            state = state or self.runtime.snapshot()
            notice = self._active_notice(state)
            if notice is None:
                return None
            value = next((v for v in reversed(self.utterances.values())
                          if v['notification_id'] == notice['id'] and self.valid(v)), None)
            card = self.card(self._notice_order(notice), state)
            trips = self.trips.snapshot()
            origin = trips['active_order']['to_zone'] if trips['active_order'] else state['driver_zone']
            # A live nearby CSV notice drives the modal without waiting for TTS.
            return {'id': state['run_id']+':'+notice['id'], 'utterance_id': value['utterance_id'] if value else None,
                    'reply_context_id': 'notification:'+state['run_id']+':'+notice['id'],
                    'notification_id': notice['id'], 'run_id': state['run_id'], 'order': card,
                    'context_kind': 'trip' if trips['active_order'] else 'feed', 'origin_zone': origin,
                    'current_order_id': trips['active_order']['order_id'] if trips['active_order'] else None,
                    'ttl_seconds': notice['remaining_seconds'], 'remaining_seconds': notice['remaining_seconds'],
                    'expires_epoch_ms': self.wall_ms()+notice['remaining_seconds']*1000,
                    'expires_at': notice['expires_at'], 'speech_text': self._notice_text(notice, card['profitability']),
                    'counterfactual': True}

    def _enqueue(self, text, state, *, order=None, orders=None, action='info', bid=None, source='reply', notice=None):
        if order is not None and orders is not None:
            raise ValueError('Specify order or orders, not both')
        identities = list(dict.fromkeys(orders if orders is not None else ([order] if order else [])))
        order = identities[0] if identities else None
        # A proposed/failed numeric action is not proof its price was spoken.
        bid = spoken_bid(text, bid)
        key = uuid.uuid4().hex
        remaining = state['remaining_seconds']
        if notice:
            remaining = min(remaining, notice['remaining_seconds'])
        elif source == 'feed':
            remaining = min(remaining, 30)
        value = {'utterance_id': key, 'run_id': state['run_id'], 'order_id': order, 'order_ids': identities,
                 'action': action, 'bid': bid, 'text': text, 'source': source,
                 'created_ts': state['simulated_at'], 'expires_at': notice['expires_at'] if notice else None,
                 'expires_epoch_ms': self.wall_ms() + remaining * 1000,
                 'reply_allowed': action in {'announce', 'recommend'},
                 'reply_deadline_epoch_ms': self.wall_ms() + min(30, remaining)*1000,
                 'notification_id': notice['id'] if notice else None,
                 'started': False, 'finished': False, 'cancelled': False,
                 'future': self.synthesizer.submit(text)}
        self.utterances[key] = value
        return value

    def valid(self, value):
        if value['cancelled'] or value['expires_epoch_ms'] <= self.wall_ms():
            return False
        state = self.runtime.snapshot()
        if state['status'] != 'running':
            return False
        if value['source'] == 'reply':
            return True
        # A reserved next trip fills the only queue slot. Suppress presentation,
        # not the recorded events; a later promotion can expose still-live notices.
        # Started audio is not cancelled by tick(), and its actual ACK stays logged.
        trips = self.trips.snapshot()
        if trips['queued_order'] is not None:
            return False
        if value['source'] == 'notification':
            active_notice = self._active_notice(state)
            if not active_notice or active_notice['id'] != value['notification_id']:
                return False
        elif value['source'] == 'feed':
            # Feed cards are silent. Only trip notifications and requested
            # answers may activate playback or a short voice-reply context.
            return False
        if not self.notifications_enabled or self.trips.contains(value['order_id']):
            return False
        if value['notification_id'] in self.dismissed_notices:
            return False
        try:
            self.runtime.validate_visible(value['order_id'], run_id=value['run_id'],
                                          notification_id=value['notification_id'])
            return True
        except RecordedShiftError:
            return False

    def public(self, value):
        result = {k: v for k, v in value.items() if k not in {'future'}}
        future = value['future']
        result['audio_ready'] = future.done() and future.exception() is None
        return result

    def tick(self):
        with self.lock:
            state = self.runtime.snapshot()
            # Flush unexecuted speech too; recognizer text is preserved verbatim.
            for event in self.speech_events.values():
                if not event['logged'] and (self.wall_ms()-event['received_ms'] > 15000 or state['status'] == 'finished'):
                    self._log_driver(event)
            if state['status'] != 'running':
                return
            selected_notice = self._active_notice(state)
            pending = []
            for value in self.utterances.values():
                if value['started'] and not value['finished'] and self.wall_ms()-value['playback_epoch_ms'] > 20000:
                    # A lost completion ACK must not block the rest of the shift.
                    value['finished'] = True
                    value['finish_ack_missing'] = True
                if not value['started'] and not value['cancelled']:
                    if not self.valid(value) or (selected_notice and value['source'] == 'feed'):
                        value['cancelled'] = True
                    else:
                        pending.append(value)
            # Keep one next order only. A long speculative narration queue would
            # announce stale offers. Replies have priority over this pending item.
            if pending or any(v['started'] and not v['finished'] for v in self.utterances.values()):
                return
            if selected_notice:
                already_spoken = any(v['notification_id'] == selected_notice['id'] and v['started']
                                     for v in self.utterances.values())
                order = self._notice_order(selected_notice)
                prediction = self.prediction(order, state)
                if not already_spoken and order['order_id'] not in self.spoken:
                    profitable = prediction.get('profitable') is True
                    self._enqueue(self._recommendation_text(order, prediction), state, order=order['order_id'],
                                  action='recommend' if profitable else 'announce',
                                  bid=prediction['recommended_bid'] if profitable else self._offered_price(order),
                                  source='notification', notice=selected_notice)
                return
            # Ordinary feed cards remain silent; only eligible smart notices
            # and explicit commands enqueue speech.

    def poll(self):
        with self.lock:
            # Inference is performed by the preparation/worker thread, not PCM upload.
            values = [self.public(v) for v in self.utterances.values()
                      if not v['started'] and self.valid(v)]
            values.sort(key=lambda x: x['source'] != 'reply')
            return {'run_id': self.runtime.run_id, 'state': self.runtime.snapshot(),
                    'utterances': values, 'smart_offer': self.smart_offer(),
                    'server_epoch_ms': self.wall_ms()}

    def speech_ready(self, identity):
        with self.lock:
            value = self.utterances.get(identity)
            allowed = value is not None and not value['started'] and self.valid(value)
            allowed = allowed and self.public(value)['audio_ready']
            return {'allowed': bool(allowed), 'utterance': self.public(value) if value else None,
                    'server_epoch_ms': self.wall_ms()}

    def speech_start(self, identity, playback_epoch_ms, *, uncertainty_ms=0):
        with self.lock:
            value = self.utterances.get(identity)
            if value is None or self.log is None:
                raise RecordedShiftError('Неизвестная реплика')
            if value['started']:
                return {'ok': True, 'duplicate': True}
            if not isinstance(playback_epoch_ms, (int, float)) or not 0 <= self.wall_ms()-playback_epoch_ms <= 60000:
                raise RecordedShiftError('Неверная временная метка начала озвучки')
            real = datetime.fromtimestamp(playback_epoch_ms / 1000, timezone.utc)
            csv_at = self.runtime.csv_time_at(real)
            # Start is a timing milestone, not proof the entire WAV was heard.
            # Commit the confirmed transcript at finish, retaining this instant.
            value['started'] = True
            value['playback_epoch_ms'] = playback_epoch_ms
            value['playback_csv_ts'] = csv_at
            value['clock_uncertainty_ms'] = uncertainty_ms
            self._timing({'speaker': 'assistant', 'utterance_id': identity,
                          'playback_epoch_ms': playback_epoch_ms, 'clock_uncertainty_ms': uncertainty_ms,
                          'event': 'playback_start', 'csv_ts': csv_at})
            if value['action'] in {'announce', 'recommend'}:
                self.spoken.add(value['order_id'])
                self.latest_spoken = identity
            return {'ok': True}

    def speech_finish(self, identity, *, completed=True, playback_position_ms=None):
        with self.lock:
            if not isinstance(completed, bool):
                raise RecordedShiftError('Укажите результат воспроизведения completed')
            if playback_position_ms is not None and (
                isinstance(playback_position_ms, bool)
                or not isinstance(playback_position_ms, (int, float))
                or not math.isfinite(playback_position_ms) or playback_position_ms < 0
            ):
                raise RecordedShiftError('Неверная позиция воспроизведения')
            value = self.utterances.get(identity)
            if value is None:
                raise RecordedShiftError('Неизвестная реплика')
            if not value['started']:
                # Do not freeze an empty terminal receipt before a delayed start
                # acknowledgement: the same finish can be retried after start.
                raise RecordedShiftError('Сначала подтвердите начало воспроизведения')
            receipt = {'completed': completed, 'playback_position_ms': playback_position_ms}
            if 'finish_receipt' in value:
                if receipt != value['finish_receipt']:
                    raise RecordedShiftError('Результат воспроизведения уже зафиксирован')
                return {'ok': True, 'duplicate': True, 'logged': value['speech_logged'],
                        'reply_deadline_epoch_ms': value['reply_deadline_epoch_ms'], 'server_epoch_ms': self.wall_ms()}
            text = ''
            reason = None
            if completed:
                text = value['text']
            elif playback_position_ms is None:
                reason = 'interrupted_position_unknown'
            else:
                prefix = getattr(self.synthesizer, 'spoken_prefix', None)
                future = value['future']
                if callable(prefix) and future.done() and future.exception() is None:
                    text = prefix(future.result(), value['text'], playback_position_ms)
                if not text:
                    reason = 'no_confirmed_words'
            if text:
                # Even late/interrupted speech stays visible; never drop it to
                # improve evaluation. Technical playback details stay out of CSV.
                bid = value['bid']
                action = value['action']
                orders = value.get('order_ids') or ([value['order_id']] if value['order_id'] else [])
                if not completed:
                    from .recorded_speech_semantics import spoken_bid, spoken_order_ids
                    bid = spoken_bid(text, bid)
                    # Explicit later references are not spoken merely because
                    # an earlier part of the same sentence was played.
                    if spoken_order_ids(value['text'], orders):
                        orders = spoken_order_ids(text, orders)
                    if (action == 'recommend' and bid is None
                            and not re.search(r'\b(?:бери|берите|возьми|возьмите|прими|примите|рекомендую)\b', text, re.I)):
                        action = 'announce'
                self.log.append(csv_ts=value['playback_csv_ts'], speaker='assistant',
                                order_ids=orders,
                                action=action, bid=bid, text=text,
                                real_ts=datetime.fromtimestamp(value['playback_epoch_ms']/1000, timezone.utc),
                                utterance_id=identity)
            self._timing({'speaker': 'assistant', 'utterance_id': identity,
                          'event': 'playback_finish', **receipt,
                          'logged_text': text, 'unconfirmed_reason': reason})
            value.update(finished=True, finish_receipt=receipt, speech_logged=bool(text))
            if value['source'] == 'feed':
                # The driver has time to reply, without blocking every subsequent
                # useful feed order for the full smart-notification lifetime.
                value['reply_deadline_epoch_ms'] = min(value['expires_epoch_ms'],
                    self.wall_ms()+self.FEED_REPLY_SECONDS*1000)
            return {'ok': True, 'logged': bool(text), 'reply_deadline_epoch_ms': value['reply_deadline_epoch_ms'],
                    'server_epoch_ms': self.wall_ms()}

    def reply_context(self, driver, identity):
        with self.lock:
            if str(driver) != str(self.runtime.metadata['driver_id']):
                raise RecordedShiftError('Уведомление относится к другому водителю.')
            if isinstance(identity, str) and identity.startswith('notification:'):
                notice = self._notification_reply(identity, self.runtime.snapshot())
                return {'remaining_seconds': notice['remaining_seconds']}
            value = self.utterances.get(identity)
            if (not value or not value['started'] or not value['reply_allowed'] or not self.valid(value)
                    or self.wall_ms() >= value['reply_deadline_epoch_ms']):
                raise RecordedShiftError('Заказ для ответа недоступен')
            return {'remaining_seconds': max(0, (value['reply_deadline_epoch_ms']-self.wall_ms())/1000)}

    def capture(self, event_id, text, command, real_ms, *, uncertainty_ms=0, reply_utterance_id=None):
        with self.lock:
            if event_id in self.speech_events:
                return
            real = datetime.fromtimestamp(real_ms / 1000, timezone.utc)
            event = {'id': event_id, 'text': text, 'command': command, 'real': real,
                     'csv_ts': self.runtime.csv_time_at(real), 'logged': False,
                     'received_ms': self.wall_ms(), 'clock_uncertainty_ms': uncertainty_ms,
                     'reply_utterance_id': reply_utterance_id}
            if isinstance(reply_utterance_id, str) and reply_utterance_id.startswith('notification:'):
                event.update(reply_context_id=reply_utterance_id, reply_utterance_id=None)
            self.speech_events[event_id] = event
            self._timing({'speaker': 'driver', 'utterance_id': event_id,
                          'speech_end_epoch_ms': real_ms, 'asr_received_epoch_ms': self.wall_ms(),
                          'clock_uncertainty_ms': uncertainty_ms})
            if not command:
                self._log_driver(event)

    def capture_fragment(self, event_id, text, real_ms, *, session_id, uncertainty_ms=0, activation_id=None):
        """Raw ASR segments are evidence, not additional driver turns in log.csv."""
        with self.lock:
            if self.log is None or event_id in self.speech_fragments:
                return
            real = datetime.fromtimestamp(real_ms/1000, timezone.utc)
            row = {'fragment_id': event_id, 'session_id': session_id,
                   'activation_id': activation_id, 'text': text,
                   'csv_ts': self.runtime.csv_time_at(real), 'speech_end_epoch_ms': real_ms,
                   'clock_uncertainty_ms': uncertainty_ms}
            with self.log.path.with_name('speech-fragments.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(row, ensure_ascii=False)+'\n')
            self.speech_fragments.add(event_id)

    def _timing(self, row):
        if self.log is not None:
            path = self.log.path.with_name('timing.jsonl')
            with path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(row, ensure_ascii=False)+'\n')

    def _log_driver(self, event, order=None, bid=None, *, context=None):
        if not event['logged'] and self.log is not None:
            # Preserve a spoken amount even if transport never submits the command.
            if bid is None:
                parsed = parse_smart_reply(event['command'] or event['text'])
                if parsed.get('action') == 'bid':
                    bid = parsed['price']
            state = self.runtime.asof(event['csv_ts'])
            known = {row['order_id'] for row in state['known_orders']}
            context = context or {}
            visible = []
            if context.get('run_id') == state['run_id']:
                view = (self.advice_views.get(context.get('advice_view_id'))
                        if context.get('screen') == 'assistant'
                        else self.feed_views.get(context.get('snapshot_id')))
                if (view and view['run_id'] == state['run_id']
                        and view.get('issued_elapsed', float('inf')) <= state['elapsed_seconds']
                        and context.get('orders') == view['orders']):
                    visible = view['orders']
            identities = referenced_order_ids(event['text'], known, visible=visible,
                selected=context.get('selected_order_id'), current=context.get('current_order_id'),
                queued=context.get('queued_order_id'))
            # The resolved target is useful for implicit 'бери' or trip-info.
            # It is never allowed to introduce a not-yet-observed order.
            if order in known and order not in identities:
                identities.append(order)
            if not identities and event.get('reply_utterance_id'):
                spoken = self.utterances.get(event['reply_utterance_id'])
                reply_action = parse_smart_reply(event['command'] or event['text']).get('action')
                if spoken and spoken['order_id'] in known and reply_action in {'accept', 'bid', 'skip'}:
                    identities = [spoken['order_id']]
            if not identities and event.get('reply_context_id'):
                try:
                    notice = self._notification_reply(event['reply_context_id'], state, require_active=False)
                except RecordedShiftError:
                    notice = None
                reply_action = parse_smart_reply(event['command'] or event['text']).get('action')
                if notice and notice['order_id'] in known and reply_action in {'accept', 'bid', 'skip'}:
                    identities = [notice['order_id']]
            self.log.append(csv_ts=event['csv_ts'], speaker='driver', order_ids=identities,
                            action='command', bid=bid, text=event['text'], real_ts=event['real'],
                            utterance_id=event['id'])
            event['logged'] = True

    def _target(self, plan, context, state, *, allow_trip=False, reply_event=None):
        selector = plan.get('selector', {'kind': 'current'})
        rows = state['feed']['orders']
        kind = selector['kind']
        if kind == 'ordinal':
            frozen = context.get('orders', [])
            if context.get('screen') == 'assistant':
                token = context.get('advice_view_id')
                view = self.advice_views.get(token) if isinstance(token, str) else None
                if (not view or view['run_id'] != state['run_id']
                        or state['elapsed_seconds'] >= view['expires_elapsed']):
                    raise RecordedShiftError('Список рекомендаций устарел. Запросите выгодные заказы снова.')
                if (not isinstance(frozen, list)
                        or not all(isinstance(item, dict) and isinstance(item.get('order_id'), str)
                                   and isinstance(item.get('profitable'), bool) for item in frozen)
                        or [{'order_id': item['order_id'], 'profitable': item['profitable']}
                            for item in frozen] != view['orders']):
                    raise RecordedShiftError('Порядок рекомендаций изменился. Уточните заказ.')
                identities = [item['order_id'] for item in view['orders']]
            else:
                token = context.get('snapshot_id')
                view = self.feed_views.get(token) if isinstance(token, str) else None
                if (not view or view['run_id'] != state['run_id']
                        or state['elapsed_seconds'] >= view['expires_elapsed']):
                    raise RecordedShiftError('Лента изменилась. Уточните заказ.')
                if (not isinstance(frozen, list)
                        or not all(isinstance(item, dict) and isinstance(item.get('order_id'), str)
                                   and isinstance(item.get('profitable'), bool) for item in frozen)
                        or [{'order_id': item['order_id'], 'profitable': item['profitable']}
                            for item in frozen] != view['orders']):
                    raise RecordedShiftError('Порядок ленты изменился. Уточните заказ.')
                identities = [x['order_id'] for x in view['orders']]
            if selector.get('profitable'):
                if not all(isinstance(item, dict) and isinstance(item.get('profitable'), bool) for item in frozen):
                    raise RecordedShiftError('Уточните номер выгодного заказа.')
                # Ordinal follows exactly the profitable badges the driver saw.
                identities = [item['order_id'] for item in frozen if item['profitable']]
            index = selector['index']-1
            if not 0 <= index < len(identities):
                raise RecordedShiftError('Такого заказа в ленте нет.')
            identity = identities[index]
            # Resolve the original index before revalidating its exact quote.
            # A vanished notification must not silently become the feed's price.
            notice_id = view.get('sources', {}).get(identity)
            selected = self.runtime.validate_visible(identity, run_id=state['run_id'], notification_id=notice_id)
            if notice_id:
                notice = next(n for n in state['notifications'] if n['id'] == notice_id)
                return dict(selected, offered_price=notice['price'], recorded_notification_id=notice_id)
        elif kind == 'id':
            identity = selector['order_id']
        elif kind == 'next' and allow_trip:
            queued = self.trips.snapshot()['queued_order']
            if queued is None:
                raise RecordedShiftError('Следующего заказа нет.')
            return queued
        elif kind == 'current':
            reply_id = context.get('reply_utterance_id')
            notice_id = context.get('notification_id')
            if context.get('reply_context_id'):
                notice = self._notification_reply(context['reply_context_id'], state)
                if notice_id and notice_id != notice['id']:
                    raise RecordedShiftError('Голосовой ответ относится к другому уведомлению.')
                notice_id = notice['id']
            if notice_id:
                notice = next((n for n in state['notifications'] if n['id'] == notice_id), None)
                if not notice or notice_id in self.dismissed_notices:
                    raise RecordedShiftError('Уточните заказ: смарт-уведомление истекло или больше не доступно.')
                selected = context.get('selected_order_id')
                if selected and selected != notice['order_id']:
                    raise RecordedShiftError('Заказ смарт-уведомления изменился. Повторите команду.')
                selected = self.runtime.validate_visible(notice['order_id'], run_id=state['run_id'], notification_id=notice_id)
                return dict(selected, offered_price=notice['price'], recorded_notification_id=notice_id)
            identity = None if reply_id else context.get('selected_order_id')
            if reply_id or (not identity and context.get('screen') != 'trip'):
                spoken = self.utterances.get(reply_id or self.latest_spoken)
                reply_at = (reply_event['real'].timestamp()*1000
                            if reply_id and reply_event and reply_event.get('reply_utterance_id') == reply_id
                            else self.wall_ms())
                if (spoken and self.valid(spoken)
                        and reply_at < spoken['reply_deadline_epoch_ms']):
                    identity = spoken['order_id']
                elif reply_id:
                    raise RecordedShiftError('Уточните заказ: срок смарт-уведомления истёк.')
            if not identity and allow_trip and context.get('screen') == 'trip':
                active = self.trips.snapshot()['active_order']
                identity = active['order_id'] if active else None
        else:
            raise RecordedShiftError('Уточните номер заказа.')
        if not identity:
            raise RecordedShiftError('Уточните заказ.')
        if allow_trip:
            trips = self.trips.snapshot()
            for order in (trips['active_order'], trips['queued_order']):
                if order and order['order_id'] == identity:
                    return order
        view = (self.advice_views.get(context.get('advice_view_id')) if context.get('screen') == 'assistant'
                else self.feed_views.get(context.get('snapshot_id')))
        if view and any(row['order_id'] == identity for row in view['orders']):
            if view['run_id'] != state['run_id'] or state['elapsed_seconds'] >= view['expires_elapsed']:
                raise RecordedShiftError('Показанный список устарел. Обновите карточку заказа.')
            notice_id = view.get('sources', {}).get(identity)
            order = self.runtime.validate_visible(str(identity), run_id=state['run_id'], notification_id=notice_id)
            if notice_id:
                return self._notice_order(next(n for n in state['notifications'] if n['id'] == notice_id))
            return order
        displayed = next((o for o in self.feed_orders(state) if o['order_id'] == identity), None)
        if displayed is not None:
            self.runtime.validate_visible(str(identity), run_id=state['run_id'],
                                          notification_id=displayed.get('recorded_notification_id'))
            return displayed
        return self.runtime.validate_visible(str(identity), run_id=state['run_id'])

    def perform(self, action, order_id, *, run_id, event_id, price=None, notification_id=None):
        """One mutation path shared by buttons and verified speech commands."""
        with self.lock:
            state = self.runtime.snapshot()
            if not run_id or run_id != state['run_id']:
                raise RecordedShiftError('Прогон изменился. Обновите состояние.')
            payload = (run_id, action, order_id, price, notification_id)
            if event_id in self.action_responses:
                saved_payload, saved = self.action_responses[event_id]
                if saved_payload != payload:
                    raise RecordedShiftError('event_id уже использован для другого действия.')
                return json.loads(json.dumps(saved))
            if action == 'complete':
                result = self.trips.complete(order_id, event_id=event_id, run_id=run_id)
            else:
                if notification_id in self.dismissed_notices:
                    raise RecordedShiftError('Смарт-уведомление больше не доступно.')
                order = self.runtime.validate_visible(str(order_id), run_id=run_id, notification_id=notification_id)
                notice = next((n for n in state['notifications']
                               if n['order_id'] == order_id and (notification_id is None or n['id'] == notification_id)), None)
                card = self.card(self._notice_order(notice) if notification_id and notice else order, state)
                if action == 'accept':
                    result = self.trips.accept(card, event_id=event_id, run_id=run_id, allow_queue=notice is not None)
                elif action == 'bid':
                    result = self.trips.bid(card, price, event_id=event_id, run_id=run_id, allow_queue=notice is not None)
                elif action == 'skip':
                    self.runtime.record_action('skip', order_id, utterance_id=event_id, run_id=run_id)
                    self.spoken.add(order_id)
                    result = {'status': 'skipped', 'order_id': order_id, 'counterfactual': True}
                else:
                    raise RecordedShiftError('Неизвестное действие с заказом.')
                if notification_id:
                    self.dismissed_notices.add(notification_id)
            snapshot = self.trip_snapshot()
            result = dict(result, trip_snapshot=snapshot, session=snapshot['session'],
                          queued_order=snapshot['queued_order'], run_id=run_id)
            self.action_responses[event_id] = (payload, json.loads(json.dumps(result)))
            return result

    def command(self, body):
        with self.lock:
            state = self.runtime.snapshot()
            context = body.get('context') or {}
            source = body.get('source', 'voice')
            if source not in {'voice', 'button'}:
                raise RecordedShiftError('Неизвестный источник команды.')
            if context.get('run_id') != state['run_id'] or state['status'] == 'idle':
                raise RecordedShiftError('Запись не запущена или прогон изменился.')
            identity = body.get('speech_event_id') if source == 'voice' else body.get('event_id') or uuid.uuid4().hex
            if identity in self.responses:
                return self.responses[identity]
            event = self.speech_events.get(identity) if source == 'voice' else None
            if source == 'voice' and (not event or not event['command']):
                raise RecordedShiftError('Нужна распознанная голосовая команда.')
            if event and event['logged']:
                raise RecordedShiftError('Команда пришла слишком поздно. Повторите запрос.')
            if (event and context.get('reply_utterance_id')
                    and context['reply_utterance_id'] != event.get('reply_utterance_id')):
                raise RecordedShiftError('Голосовой ответ не связан с этой озвучкой. Уточните заказ.')
            if event and event.get('reply_context_id'):
                bound = self._notification_reply(event['reply_context_id'], state)
                if ((context.get('reply_context_id') and context['reply_context_id'] != event['reply_context_id'])
                        or (context.get('notification_id') and context['notification_id'] != bound['id'])):
                    raise RecordedShiftError('Голосовой ответ относится к другому уведомлению. Повторите команду.')
                context = dict(context, reply_context_id=event['reply_context_id'],
                               reply_utterance_id=None, selected_order_id=None, notification_id=bound['id'])
            if event and event.get('reply_utterance_id'):
                bound = self.utterances.get(event['reply_utterance_id'])
                # A delayed ASR result keeps the old order binding. The speech
                # must have ended inside its response window; a new audible
                # offer must never reinterpret a late "бери" as its own reply.
                if (not bound or not bound['started'] or (bound['source'] == 'feed'
                        and event['real'].timestamp()*1000 >= bound['reply_deadline_epoch_ms'])):
                    raise RecordedShiftError('Время ответа на заказ истекло. Повторите команду с номером заказа.')
                if context.get('notification_id') and (not bound or bound['notification_id'] != context['notification_id']):
                    raise RecordedShiftError('Голосовой ответ относится к другому уведомлению. Повторите команду.')
                current_notice = self._active_notice(state)
                if ((bound['source'] == 'notification' and current_notice is None)
                        or (current_notice and bound['notification_id'] != current_notice['id'])):
                    raise RecordedShiftError('Смарт-уведомление закрыто или заменено. Повторите команду с номером заказа.')
                context = dict(context, reply_utterance_id=event['reply_utterance_id'], selected_order_id=None,
                               notification_id=bound.get('notification_id') if bound else None)
            text = event['command'] if event else str(body.get('text', ''))
            if not text.strip() or len(text) > 500:
                raise RecordedShiftError('Нужна команда длиной до 500 символов.')
            plan = self.router.route(text)
            if parse_smart_reply(text).get('action') == 'skip':
                plan = {'status': 'matched', 'action': 'skip_offer'}
            action = plan.get('action') if plan.get('status') == 'matched' else None
            requested = (body.get('requested_action') or context.get('requested_action')) if source == 'button' else None
            if requested in {'waiting_zone', 'shift_plan', 'orders', 'bid', 'after_dropoff', 'break', 'daily_report'}:
                action = None
                plan = {'status': 'assistant'}
            else:
                requested = None
            readonly = action in {'navigate', 'close', 'trip_info', 'current_zone', 'help', 'open_order', 'scroll'}
            advice = plan.get('status') == 'assistant' or requested is not None
            if state['status'] == 'finished' and not (source == 'button' and (action == 'complete_trip' or readonly or advice)):
                raise RecordedShiftError('Запись уже завершена.')
            order_id, bid, ui, assistant_result = None, None, None, None
            result_status, outcome = 'ok', {}
            reply = plan.get('message') or 'Уточните заказ и сумму.'
            try:
                if action in {'accept_order', 'bid_order', 'open_order'}:
                    order = self._target(plan, context, state, allow_trip=action == 'open_order', reply_event=event)
                    order_id = order['order_id']
                    if action == 'open_order':
                        ui, reply = 'open_details', 'Заказ открыт.'
                        outcome['order'] = order if order.get('source_kind') else self.card(order, state)
                    else:
                        if action == 'bid_order':
                            bid = self.prediction(order, state)['recommended_bid'] if plan.get('price_mode') == 'ai' else plan['price']
                        spoken = self.utterances.get(context.get('reply_utterance_id'))
                        notice_id = (context.get('notification_id') or order.get('recorded_notification_id')
                                     or (spoken.get('notification_id') if spoken else None))
                        outcome = self.perform('bid' if bid is not None else 'accept', order_id,
                            run_id=state['run_id'], event_id=identity, price=bid, notification_id=notice_id)
                        result_status = outcome['status']
                        reply = f'Ставлю {money(bid)} рублей.' if bid is not None else (
                            'Следующий заказ принят.' if result_status == 'queued' else 'Заказ принят.')
                        ui = 'trip'
                elif action == 'skip_offer':
                    order_id = self._target({}, context, state, reply_event=event)['order_id']
                    spoken = self.utterances.get(context.get('reply_utterance_id'))
                    outcome = self.perform('skip', order_id, run_id=state['run_id'], event_id=identity,
                                           notification_id=context.get('notification_id') or (spoken.get('notification_id') if spoken else None))
                    result_status, reply = outcome['status'], 'Пропускаю.'
                elif action == 'complete_trip':
                    active = self.trips.snapshot()['active_order']
                    if active is None:
                        raise RecordedShiftError('Принятого заказа нет.')
                    expected = context.get('current_order_id')
                    if (source == 'voice' and expected != active['order_id']) or (expected and expected != active['order_id']):
                        raise RecordedShiftError('Текущая поездка изменилась. Повторите команду.')
                    order_id = active['order_id']
                    outcome = self.perform('complete', order_id, run_id=state['run_id'], event_id=identity)
                    result_status, reply = outcome['status'], 'Поездка завершена.'
                    ui = 'trip' if outcome['trip_snapshot']['order'] else 'orders'
                elif action == 'trip_info':
                    active = self.trips.snapshot()['active_order']
                    order_id = active['order_id'] if active else None
                    reply = (f"Из района {active['from_zone']} в {active['to_zone']}, {money(active['offered_price'])} рублей."
                             if active else 'Текущей поездки нет.')
                    if active and active.get('expected_done_ts'):
                        seconds = (datetime.fromisoformat(active['expected_done_ts'])-datetime.fromisoformat(state['simulated_at'])).total_seconds()
                        reply += f' Осталось около {max(0, round(seconds/60))} минут.'
                elif action == 'current_zone':
                    reply = f"Район {state['driver_zone']}." if state['driver_zone'] else 'Район пока неизвестен.'
                elif action == 'navigate':
                    tab = plan['tab']
                    if self.trips.snapshot()['active_order']:
                        ui, reply = 'trip', 'Сначала завершите текущую поездку.'
                    else:
                        ui = tab
                        reply = {'orders': 'Открываю ленту.', 'income': 'Открываю доходы.',
                                 'priority': 'Открываю приоритет.', 'payment': 'Открываю оплату.',
                                 'zone': 'Открываю район.'}.get(tab, 'Открываю.')
                elif action == 'close':
                    ui, reply = 'close', 'Закрываю.'
                elif action == 'scroll':
                    ui, reply = 'scroll_'+plan['direction'], 'Листаю.'
                elif action == 'skip_trip':
                    reply = 'В этом прогоне перемотки нет.'
                elif action == 'notifications':
                    self.notifications_enabled = bool(plan['enabled'])
                    reply = 'Уведомления включены.' if self.notifications_enabled else 'Уведомления выключены.'
                elif action == 'help':
                    ui = 'help'
                    reply = 'Скажите: «Бери», «Ставь 300» или «Пропускай».'
                elif plan.get('status') == 'assistant' or requested:
                    target = None
                    if 'selector' in plan:
                        target_context = dict(context)
                        kind = plan['selector']['kind']
                        trips = self.trips.snapshot()
                        if kind == 'next':
                            queued = trips['queued_order']
                            if not queued or context.get('queued_order_id') != queued['order_id']:
                                raise RecordedShiftError('Следующий заказ изменился. Обновите экран.')
                        elif kind == 'current' and not any(context.get(key) for key in (
                                'notification_id', 'reply_context_id', 'reply_utterance_id')):
                            selected = context.get('selected_order_id')
                            if not selected and context.get('screen') == 'trip':
                                active = trips['active_order']
                                selected = context.get('current_order_id')
                                if not active or selected != active['order_id']:
                                    raise RecordedShiftError('Поездка изменилась. Обновите экран.')
                            if not selected:
                                raise RecordedShiftError('Выберите заказ.')
                            target_context['selected_order_id'] = selected
                        target = self._target(plan, target_context, state, allow_trip=True, reply_event=event)
                    visible = {order['order_id']: order for order in self.feed_orders(state)}
                    feed_ids = set(visible)
                    notice_cards = {}
                    for notice in state['notifications']:
                        visible.setdefault(notice['order_id'], notice['order'])
                        notice_cards.setdefault(notice['order_id'], notice)
                        if notice['id'] == context.get('notification_id'):
                            notice_cards[notice['order_id']] = notice
                    for notice_order_id, notice in notice_cards.items():
                        if notice_order_id not in feed_ids or notice['id'] == context.get('notification_id'):
                            visible[notice_order_id] = self._notice_order(notice)
                    if target and not self.trips.contains(target['order_id']):
                        # Keep the exact quote from the frozen source (feed or
                        # notification), even when another card is selected.
                        visible[target['order_id']] = target
                    self.prime(list(visible.values()), state)
                    trips = self.trips.snapshot()
                    answer_context = dict(context, **trips)
                    answer_context['orders'] = [self.card(order, state) for order in visible.values()
                                               if not self.trips.contains(order['order_id'])]
                    spoken = self.utterances.get(context.get('reply_utterance_id'))
                    if target is not None:
                        answer_context['selected_order_id'] = target['order_id']
                        if self.trips.contains(target['order_id']):
                            answer_context['orders'].append(target)
                    elif spoken or context.get('notification_id'):
                        target = self._target({}, context, state, reply_event=event)
                        answer_context['selected_order_id'] = target['order_id']
                    answer_context['requested_action'] = requested
                    assistant_result = self.recommendations.answer(text, state, answer_context)
                    if assistant_result:
                        if assistant_result.get('action') == 'orders':
                            assistant_result = self._issue_advice_view(assistant_result, state)
                        reply = assistant_result.get('speech_text') or 'Готово.'
                        ui = 'assistant'
                        if assistant_result.get('action') == 'clarify':
                            result_status = 'clarify'
                        if (assistant_result.get('action') == 'bid' and assistant_result.get('available', True)
                                and (assistant_result.get('order_id') in visible
                                     or (target and assistant_result.get('order_id') == target['order_id']))):
                            order_id = assistant_result['order_id']
                            if state['status'] == 'running' and not self.trips.contains(order_id):
                                self.runtime.validate_visible(order_id, run_id=state['run_id'],
                                    notification_id=target.get('recorded_notification_id') if target else None)
                            bid = price_value(assistant_result['recommended_price'])
                    else:
                        result_status = 'clarify'
                else:
                    result_status = 'clarify'
            except RecordedShiftError as exc:
                result_status, reply = 'clarify', str(exc)
            if event:
                explicit_bid = plan.get('price') if plan.get('price_mode') == 'explicit' else None
                self._log_driver(event, order_id, explicit_bid, context=context)
            for value in self.utterances.values():
                if not value['started']:
                    value['cancelled'] = True
            speech_order = order_id if reply_about_order(reply) else None
            if reply.startswith('Сначала завершите текущую поездку'):
                # This refusal concerns the occupied trip, not the other order
                # the driver just tried to bid on. Keep the two references apart.
                active = self.trips.snapshot()['active_order']
                speech_order = active['order_id'] if active else None
            response = self._enqueue(reply, state, order=speech_order, bid=bid) if state['status'] == 'running' else None
            if assistant_result and response:
                assistant_result = dict(assistant_result, utterance_id=response['utterance_id'])
            snapshot = self.trip_snapshot()
            result = {**outcome, 'ok': result_status != 'clarify', 'status': result_status,
                      'ui_action': ui, 'order_id': order_id,
                      'utterance_id': response['utterance_id'] if response else None,
                      'run_id': state['run_id'], 'server_epoch_ms': self.wall_ms(),
                      'text': reply, 'speech_text': reply, 'counterfactual': True,
                      'bid_source': assistant_result.get('bid_source') if assistant_result else None,
                      'assistant_result': assistant_result, 'trip_snapshot': snapshot,
                      'session': snapshot['session'], 'queued_order': snapshot['queued_order']}
            self.responses[identity] = result
            return result
