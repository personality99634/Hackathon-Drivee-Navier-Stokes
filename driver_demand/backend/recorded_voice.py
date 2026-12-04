"""Map ASR sample positions to calibrated microphone timestamps, without audio storage."""
from collections import OrderedDict
import math
import json
import logging
import threading
import time
import uuid

from fastapi import HTTPException
from .voice import VoiceSessions, direct_wake_span, normalized


class RecordedVoiceSessions(VoiceSessions):
    def _check_smart_deadline(self, session, driver, *, validate=True):
        # Recognition is evidence, not an order action. A short decoding tail
        # preserves speech ending near TTL; RecordedAssistant authorizes every
        # action against the unchanged source deadline again.
        if self.clock() >= session.reply_deadline + 2 or session.audio_seconds >= 32:
            session.closed = True
            session.replies.clear()
            self._release(session)
            raise HTTPException(409, 'Время ответа на уведомление истекло.')


class RecordedVoiceCapture:
    def __init__(self, sessions, assistant):
        self.sessions, self.assistant = sessions, assistant
        self.streams = {}
        self.lock = threading.Lock()
        self.clock = getattr(sessions, 'clock', time.monotonic)
        # Idle expiry and shutdown use the same tail cleanup as explicit DELETE.
        sessions.session_finalizer = self._flush_and_drop

    def feed(self, session_id, driver, sequence, audio, start_ms, uncertainty_ms):
        if not audio or len(audio) > 64000 or len(audio) % 2:
            raise HTTPException(422, 'Нужен непустой PCM16 mono 16 kHz, максимум 64000 байт.')
        try:
            start_ms, uncertainty_ms = float(start_ms), float(uncertainty_ms)
            if not all(math.isfinite(x) for x in (start_ms, uncertainty_ms)):
                raise ValueError()
            if not 0 <= uncertainty_ms <= 5000 or not -uncertainty_ms <= time.time()*1000-start_ms <= 30000:
                raise ValueError()
        except (TypeError, ValueError):
            raise HTTPException(422, 'Нужны калиброванные метки времени микрофона.')
        session = self.sessions._get(session_id, driver)
        with self.lock:
            if getattr(session, 'closed', False):
                raise HTTPException(404, 'Голосовая сессия закрыта.')
            stream = self.streams.setdefault(session_id, {
                'lock': threading.Lock(), 'chunks': OrderedDict(), 'offset': 0,
                'session': session, 'pending_wake': None, 'finals': OrderedDict(),
                'last_sequence': -1, 'context_id': None, 'closed': threading.Event(),
            })
        with stream['lock']:
            saved = stream['chunks'].get(sequence)
            if saved is not None:
                if saved['start_ms'] != start_ms or saved['uncertainty'] != uncertainty_ms:
                    raise HTTPException(409, 'Временная метка повторного аудиофрагмента изменилась.')
            else:
                if sequence != session.next_sequence:
                    raise HTTPException(409, 'Нарушена последовательность аудиофрагментов.')
                saved = {'first': stream['offset'], 'last': stream['offset']+len(audio)//2,
                         'start_ms': start_ms, 'uncertainty': uncertainty_ms}
                stream['chunks'][sequence] = saved
                stream['offset'] = saved['last']
            try:
                result = self.sessions.feed(session_id, driver, sequence, audio)
            except Exception:
                # The base recognizer retires a decoder on partial consumption;
                # rejected packets must not shift later calibrated sample ranges.
                if session.next_sequence <= sequence and not getattr(session, 'closed', False):
                    stream['chunks'].pop(sequence, None)
                    stream['offset'] = saved['first']
                raise
            event = result.get('speech_final_id')
            fresh = sequence > stream['last_sequence']
            if event:
                end = result.get('speech_end_audio_s')
                if end is None:
                    # Do not fake the end of speech using network receipt time.
                    raise HTTPException(503, 'Распознаватель не вернул время окончания речи.')
                sample = round(end * 16000)
                chunk = next((c for c in stream['chunks'].values() if c['first'] < sample <= c['last']), None)
                if chunk is None:
                    raise HTTPException(409, 'Не удалось восстановить время аудиофразы.')
                real_ms = chunk['start_ms'] + (sample-chunk['first'])/16
                if fresh and event not in stream['finals']:
                    self._capture_final(stream, session_id, result, real_ms, chunk['uncertainty']+32)
                    stream['finals'][event] = True
                    while len(stream['finals']) > 64:
                        stream['finals'].popitem(last=False)
                result.update(speech_event_id=event, speech_end_epoch_ms=real_ms,
                              speech_clock_uncertainty_ms=chunk['uncertainty']+32)
            if fresh:
                stream['context_id'] = result.get('wake_context_id')
                pending = stream['pending_wake']
                if pending and stream['context_id'] != pending['id']:
                    self._flush_wake(stream)
                stream['last_sequence'] = sequence
            while len(stream['chunks']) > 150:
                stream['chunks'].popitem(last=False)
            return dict(result, server_epoch_ms=time.time()*1000)

    def _fragment(self, session_id, event, text, real_ms, uncertainty, activation_id=None):
        capture = getattr(self.assistant, 'capture_fragment', None)
        if callable(capture):
            capture(event, text, real_ms, session_id=session_id,
                    uncertainty_ms=uncertainty, activation_id=activation_id)

    def _flush_wake(self, stream):
        pending = stream['pending_wake']
        if pending:
            self.assistant.capture(pending['id'], pending['text'], None, pending['real_ms'],
                                   uncertainty_ms=pending['uncertainty'])
            stream['pending_wake'] = None

    def _capture_final(self, stream, session_id, result, real_ms, uncertainty):
        """Group a confirmed address with its own final request, never smart replies."""
        session = stream['session']
        event, text, command = result['speech_final_id'], result['recognized_text'], result.get('command')
        smart_id = getattr(session, 'smart_offer_id', None)
        smart = smart_id is not None or result.get('response_mode') == 'smart_reply'
        activation = None if smart else result.get('speech_activation_id')
        self._fragment(session_id, event, text, real_ms, uncertainty,
                       activation or (None if smart else result.get('wake_context_id')))
        pending = stream['pending_wake']
        if pending and self.clock() >= pending['expires_at']:
            self._flush_wake(stream)
            pending = None
        span = direct_wake_span(text)
        standalone = (not smart and result.get('response_mode') == 'wake'
                      and not command and result.get('state') == 'listening'
                      and result.get('wake_confirmed') is True and not result.get('reason')
                      and result.get('wake_context_id') == event
                      and span is not None and not normalized(text[span[1]:]))
        if standalone:
            # A repeated address starts a new attempt; preserve the abandoned one.
            self._flush_wake(stream)
            stream['pending_wake'] = {
                'id': event, 'text': text, 'real_ms': real_ms, 'uncertainty': uncertainty,
                'expires_at': getattr(session, 'wake_at', self.clock())+15,
                'wake_audio_at': getattr(session, 'wake_audio_at', getattr(session, 'audio_seconds', 0)),
            }
            return
        joined = (pending is not None and not smart and bool(command)
                  and activation == pending['id'] and span is None and real_ms >= pending['real_ms'])
        if pending and not joined:
            self._flush_wake(stream)
        self.assistant.capture(event, pending['text']+' '+text if joined else text, command, real_ms,
                               uncertainty_ms=uncertainty, reply_utterance_id=smart_id)
        if joined:
            stream['pending_wake'] = None

    def tick(self, *, force=False):
        """Persist abandoned activations even if no more PCM packets arrive.

        Do not hold assistant.lock here: PCM takes stream.lock before that lock.
        Never let a busy decoder block the independent replay worker.
        """
        with self.lock:
            streams = list(self.streams.values())
        for stream in streams:
            if not stream['lock'].acquire(blocking=False):
                continue
            try:
                pending = stream['pending_wake']
                if pending and (force or self.clock() >= pending['expires_at']):
                    self._flush_wake(stream)
            finally:
                stream['lock'].release()

    def finish_run(self):
        """Retire the ended recording's voice channels without stopping ASR.

        Do not force-flush a held address while its command is decoding: the
        asynchronous close finalizer must receive both fragments first. This
        server starts only one recorded run; repeated finished-state polls are
        harmless and never start another disposal or wait in the replay worker.
        """
        with self.lock:
            if getattr(self, '_run_finished', False):
                return
            self._run_finished = True
        with self.sessions.lock:
            drivers = {session.driver for session in self.sessions.sessions.values()}
            drivers.update(item['driver'] for item in self.sessions.pending.values())
            # Authenticated clients can be between voice sessions when CSV ends.
            # Revoke only voice ownership to reject an already-authorized late
            # create; ordinary HTTP auth and the shared speech factory stay live.
            drivers.update(self.sessions.driver_owners)
        terminal_owner = 'recorded-finished-' + uuid.uuid4().hex
        for driver in drivers:
            self.sessions.retire_driver(driver, owner=terminal_owner,
                                        finalizer=self._flush_and_drop)

    def shutdown(self):
        # Give native close-tail finalizers a bounded opportunity to persist
        # their last request before the server's daemon threads are stopped.
        self.sessions.shutdown(finalizer_timeout=3)
        self.tick(force=True)

    def close(self, session_id, driver):
        session = self.sessions.detach(session_id, driver)
        if session is not None:
            self.sessions._dispose([session], finalizer=self._flush_and_drop)
        return {'status': 'closed'}

    def retire_driver(self, driver, *, owner=None):
        return self.sessions.retire_driver(driver, owner=owner, finalizer=self._flush_and_drop)

    def _flush_and_drop(self, session):
        with self.lock:
            stream = self.streams.get(session.session_id)
        try:
            self._flush(session)
        finally:
            with self.lock:
                self.streams.pop(session.session_id, None)
            if stream is not None:
                stream['closed'].set()

    def _flush(self, session):
        # Closing at the 30-second reply boundary must not erase a phrase whose
        # last voiced sample has already arrived. Finalize it only for logging;
        # this path can never execute a command or extend the recorded offer.
        with self.lock:
            stream = self.streams.get(session.session_id)
        recognizer = getattr(session, 'recognizer', None)
        if stream is not None:
            with stream['lock'], session.lock:
                try:
                    pending_wake = stream['pending_wake']
                    # Session disposal clears the gate fields before this
                    # callback. The stream retains its last confirmed context.
                    join_tail = (pending_wake is not None
                        and stream['context_id'] == pending_wake['id']
                        and self.clock() < pending_wake['expires_at']
                        and getattr(session, 'audio_seconds', 0)-pending_wake['wake_audio_at'] < 12
                        and getattr(session, 'smart_offer_id', None) is None)
                    decoded = getattr(session, 'retired_result', None)
                    if decoded is None and getattr(recognizer, 'speech_frames', 0) >= 4:
                        final = recognizer.AcceptWaveform(bytes(32000))
                        pending = getattr(recognizer, 'pending', None)
                        if pending is not None and not final:
                            pending[0].result(timeout=2)
                            final = recognizer.AcceptWaveform(b'')
                        if final:
                            decoded = json.loads(recognizer.Result())
                    if decoded is not None:
                        end = decoded.get('speech_end_audio_s')
                        sample = round(end*16000) if end is not None else -1
                        chunk = next((c for c in stream['chunks'].values() if c['first'] < sample <= c['last']), None)
                        if chunk and decoded.get('text'):
                            text, event = decoded['text'], uuid.uuid4().hex
                            real_ms = chunk['start_ms']+(sample-chunk['first'])/16
                            self._fragment(session.session_id, event, text, real_ms, chunk['uncertainty']+32,
                                           pending_wake['id'] if join_tail else None)
                            joined = (join_tail and direct_wake_span(text) is None
                                      and real_ms >= pending_wake['real_ms'])
                            if not joined:
                                self._flush_wake(stream)
                            self.assistant.capture(event, pending_wake['text']+' '+text if joined else text, None,
                                real_ms, uncertainty_ms=chunk['uncertainty']+32,
                                reply_utterance_id=getattr(session, 'smart_offer_id', None))
                            if joined:
                                stream['pending_wake'] = None
                except Exception as exc:
                    logging.getLogger(__name__).warning('Speech close flush failed: %s', type(exc).__name__)
                finally:
                    self._flush_wake(stream)
