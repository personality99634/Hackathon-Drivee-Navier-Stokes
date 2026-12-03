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
# The brand is out of vocabulary in the Russian model. These narrowly bounded
# phonetic spellings still require the complete two-word address, including эй.
WAKE_PATTERN = re.compile(
    r"(?<!\w)эй(?:\s+(?:драйв\s+и|драйви|драйве|драйв|драйвер|драви)|драйви)(?!\w)"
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
    closed: bool = False
    released: bool = False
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
        self.lock = threading.Lock()
        self.closed = False

    def _cleanup(self, now):
        expired = []
        for session_id, session in list(self.sessions.items()):
            if session.closed or now - session.last_activity > self.idle_ttl:
                del self.sessions[session_id]
                session.closed = True
                expired.append(session)
        return expired

    @staticmethod
    def _release(session):
        if not session.released:
            session.released = True
            close_recognizer(session.recognizer)

    def _dispose(self, sessions):
        # Never wait for decoding or resource release under the registry lock.
        for session in sessions:
            with session.lock:
                session.replies.clear()
                self._release(session)

    def _check_capacity(self, driver):
        if self.closed:
            raise HTTPException(503, "Голосовой сервер останавливается.")
        if sum(item.driver == driver for item in self.sessions.values()) >= self.per_driver:
            raise HTTPException(429, "Закройте предыдущую голосовую сессию этого водителя.")
        if len(self.sessions) >= self.max_sessions:
            raise HTTPException(503, "Все голосовые каналы заняты. Повторите позже.")

    @staticmethod
    def _response(session, **changes):
        result = {
            "session_id": session.session_id,
            "state": session.state,
            "heard": "",
            "wake_detected": False,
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

    def create(self, driver, smart_offer_id=None):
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
                self._check_capacity(driver)
        finally:
            self._dispose(expired)
        factory = self.recognizer_factory
        if smart_offer_id is not None:
            factory = getattr(factory, "create_smart_reply", factory)
        recognizer = factory()
        installed = False
        expired = []
        try:
            if smart_offer_id is not None:
                # The model may take time to load. Revalidate before allowing
                # capture, so that model loading never extends the offer TTL.
                checked_at = self.clock()
                remaining = self._validate_smart_offer(driver, smart_offer_id)
                deadline = min(deadline, checked_at + remaining)
                if self.clock() >= deadline:
                    raise HTTPException(409, "Время ответа на смарт-уведомление истекло.")
            now = self.clock()
            session = VoiceSession(uuid.uuid4().hex, driver, recognizer, now)
            if smart_offer_id is not None:
                session.smart_offer_id = smart_offer_id
                session.reply_deadline = deadline
                session.state = "listening_reply"
            with self.lock:
                expired = self._cleanup(self.clock())
                self._check_capacity(driver)
                self.sessions[session.session_id] = session
                installed = True
        finally:
            self._dispose(expired)
            if not installed:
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

    def close(self, session_id, driver):
        session = self._get(session_id, driver)
        with session.lock:
            session.closed = True
            session.replies.clear()
            self._release(session)
        with self.lock:
            self.sessions.pop(session_id, None)
        return {"status": "closed"}

    def shutdown(self):
        """Retire sessions before closing the shared optional inference pool."""
        with self.lock:
            if self.closed:
                return
            self.closed = True
            sessions = list(self.sessions.values())
            self.sessions.clear()
            for session in sessions:
                session.closed = True
        self._dispose(sessions)
        close_recognizer(self.recognizer_factory)

    def _reset_gate(self, session):
        session.state = "waiting_wake"
        session.wake_in_current_utterance = False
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
                        utterance_id = uuid.uuid4().hex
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
                if session.state == "waiting_wake":
                    session.state = "listening"
                    session.wake_at = now
                    session.wake_audio_at = session.audio_seconds
                    wake_detected = True
                session.wake_in_current_utterance = True

            if final and session.state == "listening":
                if wake_match is not None:
                    command = raw_heard[wake_match[1] :].strip(" ,.!?:;") or None
                elif not session.wake_in_current_utterance:
                    command = raw_heard.strip() or None
                else:
                    self._reset_gate(session)
                # A partial wake result can be revised by the recognizer. Do
                # not treat it as a command or leave an unconfirmed gate open.
                session.wake_in_current_utterance = False
                if command:
                    utterance_id = uuid.uuid4().hex
                    self._reset_gate(session)

            session.next_sequence += 1
            response = self._response(
                session,
                heard=heard,
                wake_detected=wake_detected,
                command=command,
                utterance_id=utterance_id,
            )
            if smart_reply is not None:
                response["smart_reply"] = smart_reply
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
            sessions.create, driver, body.smart_offer_id if body is not None else None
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
