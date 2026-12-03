"""Map ASR sample positions to calibrated microphone timestamps, without audio storage."""
from collections import OrderedDict
import math
import json
import logging
import threading
import time
import uuid

from fastapi import HTTPException
from .voice import VoiceSessions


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
            stream = self.streams.setdefault(session_id, {'lock': threading.Lock(), 'chunks': OrderedDict(), 'offset': 0})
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
                self.assistant.capture(event, result['recognized_text'], result.get('command'), real_ms,
                                       uncertainty_ms=chunk['uncertainty']+32,
                                       reply_utterance_id=getattr(session, 'smart_offer_id', None))
                result.update(speech_event_id=event, speech_end_epoch_ms=real_ms,
                              speech_clock_uncertainty_ms=chunk['uncertainty']+32)
            while len(stream['chunks']) > 150:
                stream['chunks'].popitem(last=False)
            return dict(result, server_epoch_ms=time.time()*1000)

    def close(self, session_id, driver):
        session = self.sessions.detach(session_id, driver)
        if session is not None:
            self.sessions._dispose([session], finalizer=self._flush_and_drop)
        return {'status': 'closed'}

    def retire_driver(self, driver, *, owner=None):
        return self.sessions.retire_driver(driver, owner=owner, finalizer=self._flush_and_drop)

    def _flush_and_drop(self, session):
        try:
            self._flush(session)
        finally:
            with self.lock:
                self.streams.pop(session.session_id, None)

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
                            self.assistant.capture(uuid.uuid4().hex, decoded['text'], None,
                                chunk['start_ms']+(sample-chunk['first'])/16,
                                uncertainty_ms=chunk['uncertainty']+32)
                except Exception as exc:
                    logging.getLogger(__name__).warning('Speech close flush failed: %s', type(exc).__name__)
