"""Local streaming Russian ASR with an explicit wake-phrase gate.

Audio is PCM16 little endian, mono, 16 kHz. It is consumed in memory and is
never logged or saved. This module recognizes a command; it does not execute
any driver action. The caller sends the final command to /me/assistant.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
import time
import uuid

from fastapi import Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from .smart_commands import parse_smart_reply, smart_reply_grammar


SAMPLE_RATE = 16000
MAX_CHUNK_BYTES = 64000
SMART_REPLY_SECONDS = 30.0
DEFAULT_MODEL = (
    Path(__file__).resolve().parents[2]
    / "artifacts"
    / "voice"
    / "vosk-model-small-ru-0.22"
)
# The brand is out of vocabulary. The finite phonetic spellings below include
# actual final transcripts from a driver run (voiced/unvoiced consonants).
# This is not fuzzy matching: the complete address, including эй, is required.
WAKE_PATTERN = re.compile(
    r"(?<!\w)эй(?:\s+(?:драйв\s+и|драйви|драйве|драйв|драйвер|драви|"
    r"трайви|трайве|трейви|трайби|трайди)|(?:драйви|драйве|трайви|трайве|трейви|трайби|трайди))(?!\w)"
)


def normalized(text: str) -> str:
    return " ".join(re.findall(r"[\w]+", text.lower().replace("ё", "е")))


def wake_span(text: str):
    """Find the normalized address while retaining offsets in the original text."""
    tokens = list(re.finditer(r"\w+", text))
    words = [token.group().lower().replace("ё", "е") for token in tokens]
    match = WAKE_PATTERN.search(" ".join(words))
    if match is None:
        return None
    offset, first, last = 0, None, None
    for token, word in zip(tokens, words):
        if offset <= match.start() < offset + len(word):
            first = token.start()
        if offset < match.end() <= offset + len(word):
            last = token.end()
            break
        offset += len(word) + 1
    return (first, last) if first is not None and last is not None else None


def direct_wake_span(text: str):
    """An address at the start, optionally preceded by a short greeting.

    A quoted or reported wake phrase is not an instruction to this application.
    Never remove a meaningful prefix such as 'не надо' or 'он сказал' to expose
    an executable command which the speaker did not directly address to us.
    """
    match = wake_span(text)
    if match is None or any(mark in text[:match[1]] for mark in ('"', "'", "«", "»", "“", "”")):
        return None
    prefix = normalized(text[:match[0]])
    if prefix not in {"", "привет", "здравствуй", "здравствуйте", "слушай", "пожалуйста", "ну"}:
        return None
    return match


def close_recognizer(recognizer):
    """Optional wrapper resources must not outlive their voice session."""
    close = getattr(recognizer, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            # Closing a failed decoder must not mask the original HTTP outcome.
            pass


def recognizer_diagnostics(recognizer):
    diagnostics = getattr(recognizer, "diagnostics", None)
    if not callable(diagnostics):
        return None
    try:
        value = diagnostics()
        if not isinstance(value, dict):
            return None
        # Metadata only: the sole transcript fields remain heard/command.
        forbidden = {"audio", "pcm", "text", "transcript", "heard", "command", "partial", "tokens", "prompt"}
        def metadata(item, depth=0):
            if depth > 3:
                return None
            if isinstance(item, dict):
                return {str(k): metadata(v, depth + 1) for k, v in list(item.items())[:32]
                        if str(k).lower() not in forbidden}
            if item is None or isinstance(item, (bool, int)):
                return item
            if isinstance(item, float):
                return item if math.isfinite(item) else None
            if isinstance(item, str):
                return item[:128]
            return None
        result = metadata(value)
        return result if len(json.dumps(result, ensure_ascii=False)) <= 4096 else None
    except Exception:
        return None


class VoskRecognizerFactory:
    """One immutable acoustic model shared by per-session recognizers."""

    def __init__(self, model_path=None):
        self.path = Path(
            model_path or os.environ.get("DRIVE_VOICE_MODEL", DEFAULT_MODEL)
        )
        self.model = None
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            if self.model is None:
                if not (self.path / "am" / "final.mdl").is_file():
                    raise HTTPException(
                        503,
                        "Модель распознавания речи не установлена. Запустите scripts/setup_voice.py.",
                    )
                try:
                    from vosk import Model, SetLogLevel

                    SetLogLevel(-1)
                    self.model = Model(str(self.path))
                except ImportError as exc:
                    raise HTTPException(
                        503,
                        "Не установлена библиотека vosk. Обновите зависимости сервера.",
                    ) from exc
                except Exception as exc:
                    raise HTTPException(
                        503, "Не удалось загрузить локальную модель распознавания речи."
                    ) from exc
            from vosk import KaldiRecognizer

            try:
                return KaldiRecognizer(self.model, SAMPLE_RATE)
            except Exception as exc:
                raise HTTPException(
                    503, "Не удалось открыть голосовой канал. Повторите позже."
                ) from exc

    def create_smart_reply(self):
        """Use a short-response grammar only after the offer was authorized."""
        recognizer = self()
        # Ignore out-of-vocabulary spelling variants, keeping the explicit
        # unknown-speech arc instead of substituting a valid command.
        vocabulary = [
            word
            for word in smart_reply_grammar()
            if word == "[unk]" or self.model.vosk_model_find_word(word) >= 0
        ]
        try:
            recognizer.SetGrammar(json.dumps(vocabulary, ensure_ascii=False))
        except Exception as exc:
            raise HTTPException(
                503, "Не удалось открыть распознавание ответа на заказ."
            ) from exc
        return recognizer


@dataclass
class VoiceSession:
    session_id: str
    driver: str
    recognizer: object
    last_activity: float
    next_sequence: int = 0
    audio_seconds: float = 0.0
    state: str = "waiting_wake"
    wake_at: float = 0.0
    wake_audio_at: float = 0.0
    wake_in_current_utterance: bool = False
    wake_confirmed: bool = False
    # Transcript correlation only: the final ID of a standalone, confirmed
    # address. Never used to authorize or parse an order action.
    wake_context_id: str | None = None
    closed: bool = False
    released: bool = False
    disposal_started: bool = False
    retired_result: dict | None = None
    smart_offer_id: str | None = None
    reply_deadline: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)
    replies: OrderedDict = field(default_factory=OrderedDict)


class VoiceSessions:
    def __init__(
        self,
        recognizer_factory,
        *,
        clock=time.monotonic,
        idle_ttl=90.0,
        max_sessions=16,
        per_driver=2,
        smart_offer_validator=None,
    ):
        self.recognizer_factory = recognizer_factory
        self.clock = clock
        self.idle_ttl = idle_ttl
        self.max_sessions = max_sessions
        self.per_driver = per_driver
        self.smart_offer_validator = smart_offer_validator
        self.sessions: dict[str, VoiceSession] = {}
        self.pending = {}
        self.retiring = {}
        self.tombstones = OrderedDict()
        self.driver_owners = {}
        self.session_finalizer = None
        self.lock = threading.Lock()
        self.closed = False

    def _cleanup(self, now):
        for key, (_, at) in list(self.tombstones.items()):
            if now - at > max(180, self.idle_ttl * 2):
                self.tombstones.pop(key, None)
        expired = []
        for session_id, session in list(self.sessions.items()):
            if session.closed or now - session.last_activity > self.idle_ttl:
                del self.sessions[session_id]
                session.closed = True
                session.wake_context_id = None
                self._remember_closed(session_id, session.driver)
                self.retiring[session_id] = session
                expired.append(session)
        return expired

    def _remember_closed(self, session_id, driver):
        self.tombstones[session_id] = (driver, self.clock())
        self.tombstones.move_to_end(session_id)
        while len(self.tombstones) > 1024:
            self.tombstones.popitem(last=False)

    @staticmethod
    def _release(session):
        session.wake_context_id = None
        if not session.released:
            session.released = True
            close_recognizer(session.recognizer)

    def _dispose(self, sessions, *, finalizer=None):
        # Detach first. A busy native decoder or recorded tail flush must not
        # prevent the next wake/reply session from acquiring the driver's slot.
        # Retiring resources still count towards the global bound.
        finalizer = finalizer or self.session_finalizer
        for session in sessions:
            with self.lock:
                if session.disposal_started:
                    continue
                session.disposal_started = True
            def finish(item=session):
                try:
                    if finalizer is not None:
                        finalizer(item)
                finally:
                    with item.lock:
                        item.replies.clear()
                        self._release(item)
                    with self.lock:
                        self.retiring.pop(item.session_id, None)
            if finalizer is not None or not session.lock.acquire(blocking=False):
                threading.Thread(target=finish, name="voice-session-close", daemon=True).start()
            else:
                session.lock.release()
                finish()

    def _check_capacity(self, driver):
        if self.closed:
            raise HTTPException(503, "Голосовой сервер останавливается.")
        count = sum(item.driver == driver for item in self.sessions.values())
        count += sum(item['driver'] == driver and not item['cancelled'] for item in self.pending.values())
        if count >= self.per_driver:
            raise HTTPException(429, "Закройте предыдущую голосовую сессию этого водителя.")
        if len(self.sessions) + len(self.pending) + len(self.retiring) >= self.max_sessions:
            raise HTTPException(503, "Все голосовые каналы заняты. Повторите позже.")

    @staticmethod
    def _response(session, **changes):
        result = {
            "session_id": session.session_id,
            "state": session.state,
            "heard": "",
            "wake_detected": False,
            "wake_confirmed": session.wake_confirmed,
            "wake_provisional": session.state == "listening" and not session.wake_confirmed,
            "wake_context_id": session.wake_context_id if not session.smart_offer_id and not session.closed else None,
            "speech_activation_id": None,
            "command": None,
            "utterance_id": None,
            "next_sequence": session.next_sequence,
            "response_mode": "smart_reply" if session.smart_offer_id else "wake",
            "smart_offer_id": session.smart_offer_id,
            **changes,
        }
        diagnostics = recognizer_diagnostics(session.recognizer)
        if diagnostics is not None:
            result["diagnostics"] = diagnostics
        return result

    def _validate_smart_offer(self, driver, offer_id):
        if self.smart_offer_validator is None:
            raise HTTPException(
                409, "Нет активного смарт-уведомления для голосового ответа."
            )
        context = self.smart_offer_validator(driver, offer_id)
        try:
            remaining = float(context["remaining_seconds"])
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(409, "Смарт-уведомление уже недоступно.") from exc
        if not math.isfinite(remaining) or remaining <= 0:
            raise HTTPException(409, "Время ответа на смарт-уведомление истекло.")
        return min(SMART_REPLY_SECONDS, remaining)

    def create(self, driver, smart_offer_id=None, client_session_id=None, *, owner=None):
        if client_session_id is not None and not re.fullmatch(r"[a-f0-9]{32}", client_session_id):
            raise HTTPException(422, "Некорректный идентификатор голосового запроса.")
        session_id = client_session_id or uuid.uuid4().hex
        now = self.clock()
        remaining = (
            self._validate_smart_offer(driver, smart_offer_id)
            if smart_offer_id is not None
            else 0.0
        )
        deadline = now + remaining if smart_offer_id is not None else 0.0
        expired = []
        try:
            with self.lock:
                expired = self._cleanup(self.clock())
                if driver in self.driver_owners and self.driver_owners[driver] != owner:
                    raise HTTPException(401, "Голосовое подключение заменено новым.")
                if session_id in self.tombstones:
                    raise HTTPException(409, "Голосовой запрос уже отменён.")
                if session_id in self.sessions or session_id in self.pending:
                    raise HTTPException(409, "Голосовой запрос уже создан.")
                self._check_capacity(driver)
                pending = {'driver': driver, 'cancelled': False, 'owner': owner}
                self.pending[session_id] = pending
        finally:
            self._dispose(expired)
        factory = self.recognizer_factory
        if smart_offer_id is not None:
            factory = getattr(factory, "create_smart_reply", factory)
        recognizer = None
        installed = False
        expired = []
        try:
            recognizer = factory()
            if smart_offer_id is not None:
                # The model may take time to load. Revalidate before allowing
                # capture, so that model loading never extends the offer TTL.
                checked_at = self.clock()
                remaining = self._validate_smart_offer(driver, smart_offer_id)
                deadline = min(deadline, checked_at + remaining)
                if self.clock() >= deadline:
                    raise HTTPException(409, "Время ответа на смарт-уведомление истекло.")
            now = self.clock()
            session = VoiceSession(session_id, driver, recognizer, now)
            if smart_offer_id is not None:
                session.smart_offer_id = smart_offer_id
                session.reply_deadline = deadline
                session.state = "listening_reply"
            with self.lock:
                expired = self._cleanup(self.clock())
                if self.closed:
                    raise HTTPException(503, "Голосовой сервер останавливается.")
                if pending['cancelled'] or session_id in self.tombstones:
                    raise HTTPException(409, "Голосовой запрос уже отменён.")
                if driver in self.driver_owners and self.driver_owners[driver] != owner:
                    raise HTTPException(401, "Голосовое подключение заменено новым.")
                self.pending.pop(session_id, None)
                self.sessions[session.session_id] = session
                installed = True
        finally:
            with self.lock:
                self.pending.pop(session_id, None)
            self._dispose(expired)
            if not installed and recognizer is not None:
                close_recognizer(recognizer)
        return self._response(
            session,
            sample_rate=SAMPLE_RATE,
            channels=1,
            format="pcm_s16le",
            wake_phrase="Эй, драйви",
            remaining_seconds=max(0.0, deadline - self.clock()) if smart_offer_id is not None else None,
        )

    def _get(self, session_id, driver):
        with self.lock:
            expired = self._cleanup(self.clock())
            session = self.sessions.get(session_id)
        self._dispose(expired)
        if session is None or session.driver != driver:
            raise HTTPException(404, "Голосовая сессия не найдена или истекла.")
        return session

    def detach(self, session_id, driver):
        """Cancel this exact identity, including a POST whose response was lost."""
        with self.lock:
            session = self.sessions.get(session_id)
            pending = self.pending.get(session_id)
            tombstone = self.tombstones.get(session_id)
            actual_driver = session.driver if session else pending['driver'] if pending else tombstone[0] if tombstone else driver
            if actual_driver != driver or not re.fullmatch(r"[a-f0-9]{32}", session_id):
                raise HTTPException(404, "Голосовая сессия не найдена или истекла.")
            self._remember_closed(session_id, driver)
            if pending is not None:
                pending['cancelled'] = True
            if session is not None:
                self.sessions.pop(session_id)
                session.closed = True
                session.wake_context_id = None
                self.retiring[session_id] = session
            return session

    def close(self, session_id, driver):
        session = self.detach(session_id, driver)
        if session is not None:
            self._dispose([session])
        return {"status": "closed"}

    def retire_driver(self, driver, *, owner=None, finalizer=None):
        """Called only after authenticated replacement of a recorded client."""
        with self.lock:
            if owner is not None:
                self.driver_owners[driver] = owner
            sessions = [item for item in self.sessions.values() if item.driver == driver]
            for session in sessions:
                self.sessions.pop(session.session_id)
                session.closed = True
                session.wake_context_id = None
                self.retiring[session.session_id] = session
                self._remember_closed(session.session_id, driver)
            for key, item in self.pending.items():
                if item['driver'] == driver:
                    item['cancelled'] = True
                    self._remember_closed(key, driver)
        self._dispose(sessions, finalizer=finalizer)
        return {"status": "closed"}

    def shutdown(self, *, finalizer_timeout=0):
        """Retire sessions, optionally drain close tails, then close inference.

        Recorded logging may need the shared decoder to finish an already
        captured phrase. Waiting is opt-in and capped at three real seconds;
        the normal city caller retains its non-waiting shutdown behavior.
        """
        timeout = float(finalizer_timeout)
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("finalizer_timeout must be finite and nonnegative")
        timeout = min(timeout, 3.0)
        with self.lock:
            if self.closed:
                return
            self.closed = True
            sessions = list(self.sessions.values())
            self.sessions.clear()
            for session in sessions:
                session.closed = True
                session.wake_context_id = None
                self.retiring[session.session_id] = session
            for pending in self.pending.values():
                pending['cancelled'] = True
        self._dispose(sessions)
        deadline = time.monotonic() + timeout
        while timeout:
            with self.lock:
                drained = not self.retiring
            remaining = deadline - time.monotonic()
            if drained or remaining <= 0:
                break
            # Never keep the manager lock while a finalizer needs it to retire,
            # and never use the injectable simulation clock for this bound.
            time.sleep(min(.01, remaining))
        close_recognizer(self.recognizer_factory)

    def _reset_gate(self, session):
        session.state = "waiting_wake"
        session.wake_in_current_utterance = False
        session.wake_confirmed = False
        session.wake_context_id = None
        session.wake_at = session.wake_audio_at = 0.0

    def _check_smart_deadline(self, session, driver, *, validate=True):
        try:
            if validate:
                self._validate_smart_offer(driver, session.smart_offer_id)
            # Validation may synchronize the city; read the clock afterwards.
            if self.clock() >= session.reply_deadline or session.audio_seconds >= SMART_REPLY_SECONDS:
                raise HTTPException(409, "Время ответа на смарт-уведомление истекло.")
        except Exception:
            session.closed = True
            session.replies.clear()
            self._release(session)
            raise

    def _gate_expired(self, session, *, check_audio=True):
        return session.state == "listening" and (
            self.clock() - session.wake_at >= 15.0
            or (check_audio and session.audio_seconds - session.wake_audio_at >= 12.0)
        )

    def feed(self, session_id, driver, sequence, audio):
        started = time.perf_counter()
        validation_seconds = 0.0
        if not audio or len(audio) > MAX_CHUNK_BYTES or len(audio) % 2:
            raise HTTPException(
                422,
                "Нужен непустой PCM16 mono 16000 Hz, максимум 64000 байт на фрагмент.",
            )
        session = self._get(session_id, driver)
        digest = hashlib.sha256(audio).digest()
        with session.lock:
            if session.closed:
                raise HTTPException(404, "Голосовая сессия закрыта.")
            session.last_activity = now = self.clock()
            if session.smart_offer_id is not None:
                checking = time.perf_counter()
                # PCM transport is not an order action. Do not synchronize the
                # city or wait for its shared lock on every 200 ms packet.
                # A final command is authorized again below and on submission.
                self._check_smart_deadline(session, driver, validate=False)
                validation_seconds += time.perf_counter() - checking
            cached = session.replies.get(sequence)
            if cached:
                if cached[0] != digest:
                    raise HTTPException(
                        409, "Повторный номер фрагмента содержит другое аудио."
                    )
                if session.smart_offer_id is not None and cached[1].get("command"):
                    self._check_smart_deadline(session, driver)
                return dict(cached[1])
            if sequence != session.next_sequence:
                raise HTTPException(
                    409, f"Ожидается фрагмент sequence={session.next_sequence}."
                )
            if session.state == "reply_complete":
                raise HTTPException(409, "Ответ на смарт-уведомление уже распознан.")

            reason = None
            decoding = time.perf_counter()
            decode_stage = "gate_reset"
            try:
                if self._gate_expired(session):
                    self._reset_gate(session)
                    session.recognizer.Reset()
                    reason = "timeout"
                session.audio_seconds += len(audio) / (SAMPLE_RATE * 2)
                decode_stage = "accept_waveform"
                final = bool(session.recognizer.AcceptWaveform(audio))
                decode_stage = "read_result"
                decoded = (
                    session.recognizer.Result()
                    if final
                    else session.recognizer.PartialResult()
                )
                decode_stage = "parse_result"
                result = json.loads(
                    decoded
                )
                raw_heard = str(result.get("text" if final else "partial", ""))
                if final and not raw_heard.strip():
                    # A final decoder rejection is different from an empty
                    # streaming heartbeat. Let the client stop showing an old
                    # provisional word and explicitly invite a fresh attempt.
                    reason = "no_speech"
                oversized_final = final and len(raw_heard) > 500
                display_heard = raw_heard[:500]
                heard = (
                    " ".join(display_heard.lower().replace("ё", "е").split())
                    if session.smart_offer_id is not None
                    else normalized(display_heard)
                )
                if oversized_final:
                    # A clipped prefix can lose a negation or a second amount.
                    # Bound display text, but never execute a truncated final.
                    raw_heard = ""
                    if session.smart_offer_id is None:
                        self._reset_gate(session)
                    decode_stage = "oversized_reset"
                    session.recognizer.Reset()
                    reason = "utterance_too_long"
                else:
                    raw_heard = display_heard
            except Exception as exc:
                # A failed decoder may already have consumed bytes. Do not let a
                # retry append those bytes a second time to an uncertain state.
                session.closed = True
                session.replies.clear()
                self._release(session)
                # Exception messages and tracebacks may contain decoder text.
                # Report only the stage/type and timings, never PCM or tokens.
                logging.getLogger(__name__).error(
                    "Voice decoder failed mode=%s stage=%s exception_type=%s sequence=%d validation_ms=%.1f decode_ms=%.1f",
                    "smart_reply" if session.smart_offer_id else "wake",
                    decode_stage, type(exc).__name__, sequence,
                    validation_seconds * 1000,
                    (time.perf_counter() - decoding) * 1000,
                )
                raise HTTPException(
                    503, "Ошибка распознавания. Создайте новую голосовую сессию."
                ) from exc

            decode_seconds = time.perf_counter() - decoding
            if session.closed:
                if self.session_finalizer is not None:
                    # Preserve already consumed speech only for the recorded
                    # close logger. A retired channel never returns a command.
                    if final:
                        session.retired_result = result
                else:
                    self._release(session)
                raise HTTPException(404, "Голосовая сессия закрыта.")
            if session.smart_offer_id is not None:
                checking = time.perf_counter()
                # Partial packets cannot act. Always authorize a final after
                # decoding; the action endpoint validates again atomically.
                self._check_smart_deadline(session, driver, validate=final)
                validation_seconds += time.perf_counter() - checking
            expired_after_decode = self._gate_expired(session, check_audio=False)
            if expired_after_decode:
                self._reset_gate(session)
                try:
                    session.recognizer.Reset()
                except Exception as exc:
                    session.closed = True
                    self._release(session)
                    raise HTTPException(503, "Ошибка распознавания. Создайте новую голосовую сессию.") from exc
                reason = "timeout"
            session.last_activity = now = self.clock()
            wake_match = wake_span(raw_heard) if not expired_after_decode else None
            addressed_wake = direct_wake_span(raw_heard) if wake_match else None
            wake_detected = False
            command = None
            utterance_id = None
            # Use one identity for this final, whether it is an address, an
            # executable command, or speech outside an active command window.
            speech_final_id = uuid.uuid4().hex if final and raw_heard else None
            speech_activation_id = None
            smart_reply = None
            if session.smart_offer_id is not None:
                if final and heard and not oversized_final:
                    # Both sides parse again: ASR never executes an action and
                    # the response endpoint rechecks the live offer atomically.
                    # Only a leading address is optional. Never discard an
                    # earlier negation or instruction to salvage a command.
                    leading_wake = wake_match and not raw_heard[: wake_match[0]].strip(
                        " ,.!?:;"
                    )
                    reply_text = (
                        raw_heard[wake_match[1] :].strip(" ,.!?:;") if leading_wake else raw_heard.strip()
                    )
                    smart_reply = parse_smart_reply(reply_text)
                    if smart_reply["action"] == "clarify":
                        reason = "clarify"
                    else:
                        command = reply_text
                        utterance_id = speech_final_id
                        session.state = "reply_complete"
            elif wake_match is not None and addressed_wake is None:
                # Do not turn 'он сказал: эй драйви, прими первый заказ' into an
                # actual acceptance by silently discarding the reporting clause.
                if final:
                    self._reset_gate(session)
                    reason = "wake_not_addressed"
                wake_match = None
            elif addressed_wake is not None:
                wake_match = addressed_wake
                # This packet contains a fresh address after the previous
                # window expired. Do not mask it with the old window's timeout.
                if reason == "timeout":
                    reason = None
                if session.state == "waiting_wake":
                    session.state = "listening"
                    session.wake_at = now
                    session.wake_audio_at = session.audio_seconds
                    wake_detected = True
                session.wake_in_current_utterance = True
                if final:
                    # The partial preview reserves context but does not tell the
                    # UI that the address is confirmed. Start the command window
                    # at the confirmed standalone address, not an earlier guess.
                    wake_detected = not session.wake_confirmed
                    session.wake_confirmed = True
                    session.wake_at = now
                    session.wake_audio_at = session.audio_seconds

            if final and session.state == "listening":
                if wake_match is not None:
                    command = raw_heard[wake_match[1] :].strip(" ,.!?:;") or None
                    # A fresh address starts its own transcript context. A
                    # whole address+request is already one final and must not
                    # borrow an earlier standalone activation.
                    session.wake_context_id = None if command else speech_final_id
                elif not session.wake_in_current_utterance:
                    command = raw_heard.strip() or None
                    if command and session.wake_confirmed:
                        speech_activation_id = session.wake_context_id
                else:
                    self._reset_gate(session)
                # A partial wake result can be revised by the recognizer. Do
                # not treat it as a command or leave an unconfirmed gate open.
                session.wake_in_current_utterance = False
                if command:
                    utterance_id = speech_final_id
                    self._reset_gate(session)

            session.next_sequence += 1
            response = self._response(
                session,
                heard=heard,
                wake_detected=wake_detected,
                command=command,
                utterance_id=utterance_id,
                speech_activation_id=speech_activation_id,
            )
            if smart_reply is not None:
                response["smart_reply"] = smart_reply
            if final and raw_heard:
                # Optional metadata for recorded evaluation. Normal city mode
                # still does not persist transcripts or audio.
                response["speech_final_id"] = speech_final_id
                response["recognized_text"] = raw_heard
                if isinstance(result.get("speech_end_audio_s"), (int, float)):
                    response["speech_end_audio_s"] = result["speech_end_audio_s"]
            if reason:
                response["reason"] = reason
            response["timing"] = {
                "processing_ms": round((time.perf_counter() - started) * 1000, 3),
                "validation_ms": round(validation_seconds * 1000, 3),
                "decode_ms": round(decode_seconds * 1000, 3),
            }
            if response["timing"]["processing_ms"] >= 1000:
                logging.getLogger(__name__).warning(
                    "Slow voice packet mode=%s processing_ms=%.1f validation_ms=%.1f decode_ms=%.1f",
                    "smart_reply" if session.smart_offer_id else "wake",
                    response["timing"]["processing_ms"], response["timing"]["validation_ms"],
                    response["timing"]["decode_ms"],
                )
            session.replies[sequence] = (digest, response)
            while len(session.replies) > 8:
                session.replies.popitem(last=False)
            return dict(response)


class VoiceSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    smart_offer_id: str | None = Field(default=None, min_length=1, max_length=128)
    client_session_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


def register_voice_routes(
    app, current_driver, model_path=None, *, manager=None, smart_offer_validator=None
):
    """Register authenticated routes, lazily loading model at first session."""
    if manager is None:
        from .voice_recognition import create_recognizer_factory
        sessions = VoiceSessions(
            create_recognizer_factory(model_path), smart_offer_validator=smart_offer_validator
        )
    else:
        sessions = manager
    if manager is not None and smart_offer_validator is not None:
        sessions.smart_offer_validator = smart_offer_validator
    app.state.voice_sessions = sessions

    @app.post("/me/voice/sessions")
    async def create_voice_session(
        body: VoiceSessionRequest | None = None, driver=Depends(current_driver)
    ):
        return await asyncio.to_thread(
            sessions.create, driver, body.smart_offer_id if body is not None else None,
            body.client_session_id if body is not None else None
        )

    @app.post("/me/voice/sessions/{session_id}/audio")
    async def voice_audio(
        session_id: str,
        request: Request,
        sequence: int = Query(ge=0),
        driver=Depends(current_driver),
    ):
        content_type = request.headers.get("content-type", "").split(";")[0].lower()
        if content_type not in ("application/octet-stream", "audio/pcm"):
            raise HTTPException(
                415,
                "Content-Type должен быть application/octet-stream (PCM16 LE mono 16000 Hz).",
            )
        audio = bytearray()
        async for chunk in request.stream():
            if len(audio) + len(chunk) > MAX_CHUNK_BYTES:
                raise HTTPException(413, "Аудиофрагмент превышает 64000 байт.")
            audio.extend(chunk)
        return await asyncio.to_thread(
            sessions.feed, session_id, driver, sequence, bytes(audio)
        )

    @app.delete("/me/voice/sessions/{session_id}")
    async def delete_voice_session(session_id: str, driver=Depends(current_driver)):
        return await asyncio.to_thread(sessions.close, session_id, driver)

    return sessions
