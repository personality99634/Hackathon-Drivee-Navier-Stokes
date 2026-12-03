"""Local speech segmentation and asynchronous, full-utterance recognition.

Vosk supplies provisional text only. GigaAM supplies the final transcript;
neither this module nor the models execute application actions. PCM stays in
bounded memory. All model downloads belong to scripts/setup_voice.py.
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import Future
import json
import logging
import os
from pathlib import Path
import queue
import re
import threading
import time

import numpy as np
from fastapi import HTTPException

from .voice import SAMPLE_RATE, VoskRecognizerFactory, direct_wake_span, normalized


MODEL_ROOT = Path(__file__).resolve().parents[2] / "artifacts" / "voice"
FRAME_SAMPLES = 512
FRAME_BYTES = FRAME_SAMPLES * 2
FRAME_SECONDS = FRAME_SAMPLES / SAMPLE_RATE
# Acoustic boundary context for cropped utterances, not extra waiting time.
# 400 ms on each side avoids word-joining artifacts observed after VAD cuts.
DECODE_PADDING = bytes(SAMPLE_RATE * 2 * 4 // 10)
V4_FILES = ("model.int8.onnx", "tokens.txt")
V3_FILES = (
    "v3_rnnt_encoder.int8.onnx", "v3_rnnt_decoder.int8.onnx",
    "v3_rnnt_joint.int8.onnx", "v3_vocab.txt", "config.json",
)

# A narrow diagnostic trigger, never permission to activate. A second final
# model AND the provisional decoder must confirm the complete direct address.
_UNCERTAIN_WAKE = re.compile(
    r"^\s*(?:(?:эй|э|3)[ ,.!?:;]+)?(?:драйви|драйве|драйвик|дройвик|драви|эдрайви|трайви|трайве|трейви|трайби|трайди)(?!\w)",
    re.IGNORECASE,
)


def wake_recheck_span(text: str, preview_text: str):
    if not text or len(text) > 500 or direct_wake_span(text) is not None:
        return None
    if direct_wake_span(preview_text) is None:
        return None
    candidate = _UNCERTAIN_WAKE.match(text)
    return candidate.span() if candidate else None


def restore_wake_prefix(text: str, span, verification: str) -> str:
    """Restore only the address; prices/negations/entities stay from v4 final."""
    verified_span = direct_wake_span(verification)
    if span is None or verified_span is None:
        return text
    tail = text[span[1]:]
    # A second final which hears an extra refusal/condition cannot authorize the
    # first model's positive command by merely fixing its wake prefix.
    safeguards = {"не", "нет", "нельзя", "если", "потом", "позже", "отмена", "передумал", "передумала", "сказал", "сказала"}
    secondary = set(normalized(verification[verified_span[1]:]).split()) & safeguards
    if secondary - set(normalized(tail).split()):
        return text
    return "эй драйви" + (tail if not tail or tail[0] in " ,.!?:;" else " " + tail)


def model_ready(root, engine):
    if engine == "hybrid":
        return model_ready(root, "gigaam-v4") and model_ready(root, "gigaam-v3")
    folder = Path(root) / ("gigaam-v4-ctc-int8" if engine == "gigaam-v4" else "gigaam-v3-rnnt-int8")
    return all((folder / name).is_file() for name in (V4_FILES if engine == "gigaam-v4" else V3_FILES))


class SileroStream:
    """Per-speaker-channel VAD state; shared immutable ONNX weights, 16 kHz.

    State/context layout follows the Silero VAD ONNX interface (MIT).
    VAD identifies speech, not the identity of the person speaking.
    """

    def __init__(self, session):
        self.session = session
        self.reset()

    def reset(self):
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.context = np.zeros((1, 64), dtype=np.float32)

    def __call__(self, pcm):
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32).reshape(1, -1) / 32768.0
        if samples.shape[1] != FRAME_SAMPLES:
            raise ValueError("Silero expects a 32 ms PCM frame")
        inputs = np.concatenate((self.context, samples), axis=1)
        probability, self.state = self.session.run(
            None, {"input": inputs, "state": self.state, "sr": np.array(SAMPLE_RATE, dtype=np.int64)}
        )
        self.context = samples[:, -64:].copy()
        return float(probability.reshape(-1)[0])

    def peek(self, pcm):
        """Check a packet's incomplete tail without advancing recurrent state."""
        if not 0 < len(pcm) < FRAME_BYTES:
            raise ValueError("peek expects an incomplete PCM frame")
        state, context = self.state.copy(), self.context.copy()
        try:
            return self(pcm + bytes(FRAME_BYTES - len(pcm)))
        finally:
            self.state, self.context = state, context


class CommandTranscriber:
    """One CPU model, loaded once; callers serialize decoding via the worker."""

    def __init__(self, engine="gigaam-v4", root=MODEL_ROOT, threads=3):
        if engine not in {"gigaam-v4", "gigaam-v3"}:
            raise ValueError("A decoder must be gigaam-v4 or gigaam-v3; hybrid belongs to the factory")
        self.engine, self.root, self.threads = engine, Path(root), threads
        self.model = None
        self.lock = threading.Lock()

    def load(self):
        with self.lock:
            if self.model is not None:
                return
            if not model_ready(self.root, self.engine):
                raise HTTPException(503, "Модель точного распознавания не установлена. Запустите scripts/setup_voice.py.")
            if self.engine == "gigaam-v4":
                import sherpa_onnx

                folder = self.root / "gigaam-v4-ctc-int8"
                self.model = sherpa_onnx.OfflineRecognizer.from_nemo_ctc(
                    model=str(folder / V4_FILES[0]), tokens=str(folder / V4_FILES[1]),
                    num_threads=self.threads, sample_rate=SAMPLE_RATE, feature_dim=64,
                )
            else:
                import onnx_asr
                import onnxruntime as ort

                options = ort.SessionOptions()
                options.intra_op_num_threads = self.threads
                options.inter_op_num_threads = 1
                self.model = onnx_asr.load_model(
                    "gigaam-v3-rnnt", self.root / "gigaam-v3-rnnt-int8",
                    quantization="int8", providers=["CPUExecutionProvider"], sess_options=options,
                )

    def transcribe(self, pcm):
        self.load()
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        if not len(samples):
            return ""
        if self.engine == "gigaam-v4":
            stream = self.model.create_stream()
            stream.accept_waveform(SAMPLE_RATE, samples)
            self.model.decode_stream(stream)
            return stream.result.text.strip()
        return self.model.recognize(samples, sample_rate=SAMPLE_RATE).strip()


class QualityRecognizer:
    """Vosk-compatible stream with revisable, asynchronous final hypotheses."""

    def __init__(self, preview, vad, submit, *, engine, mode="wake", clock=time.monotonic,
                 endpoint_seconds=None, max_segment_seconds=12.0):
        self.preview, self.vad, self.submit = preview, vad, submit
        self.engine, self.mode, self.clock = engine, mode, clock
        self.endpoint_frames = int(np.ceil((endpoint_seconds or (0.928 if mode == "smart_reply" else 0.736)) / FRAME_SECONDS))
        # Decode during the existing endpoint pause, not after it. This is only
        # speculative computation: a result cannot leave the recognizer before
        # the full pause, and any newly received speech revokes that result.
        # Keeping the same five trailing frames makes its PCM identical to the
        # former late submission when the speaker does not resume.
        self.decode_frames = min(self.endpoint_frames, int(np.ceil(0.320 / FRAME_SECONDS)))
        self.max_frames = int(max_segment_seconds / FRAME_SECONDS)
        # Retain quiet initial negations and a short pause before louder speech.
        self.pre_roll = deque(maxlen=24)  # 768 ms, bounded per audio channel.
        self.remaining = bytearray()
        self.segment = bytearray()
        self.speech_frames = self.silent_frames = 0
        self.pending = None
        self.revision = 0
        self.blocked = self.closed = False
        self.partial = ""
        self.final = None
        # Absolute PCM position, retained across wake-gate resets. A final's
        # timestamp is the last voiced frame, not the trailing endpoint silence.
        self.received_samples = 0
        self.frame_end_sample = 0
        self.last_speech_end_sample = 0
        self.metrics = {"engine": engine, "mode": mode, "segment_ms": 0.0,
                        "inference_ms": 0.0, "queue_ms": 0.0, "last_reason": "listening"}

    def diagnostics(self):
        return dict(self.metrics, pending=self.pending is not None)

    def _cancel(self):
        self.revision += 1
        if self.pending is not None:
            self.pending[0].cancel()
            self.pending = None

    def _clear_segment(self):
        self.segment.clear()
        self.pre_roll.clear()
        self.speech_frames = self.silent_frames = 0
        self.partial = ""
        self.preview.Reset()

    def Reset(self):
        self._cancel()
        self._clear_segment()
        self.remaining.clear()
        self.vad.reset()
        self.blocked = False
        self.final = None

    def close(self):
        if not self.closed:
            self.closed = True
            self.Reset()

    def _frame(self, frame):
        probability = self.vad(frame)
        speech = probability >= (0.35 if self.segment or self.blocked else 0.55)
        if speech:
            self.last_speech_end_sample = self.frame_end_sample
        if self.blocked:
            self.silent_frames = 0 if speech else self.silent_frames + 1
            if self.silent_frames >= self.endpoint_frames:
                self.blocked = False
                self._clear_segment()
            return
        if not self.segment:
            self.pre_roll.append(frame)
            if not speech:
                return
            self.segment.extend(b"".join(self.pre_roll))
            self.pre_roll.clear()
            self.speech_frames = 1
        else:
            self.segment.extend(frame)
            if speech:
                self.speech_frames += 1
        if speech:
            self.silent_frames = 0
            if self.pending is not None:
                # Speech resumed while decoding: its previous result is stale.
                self._cancel()
            self.metrics["last_reason"] = "listening"
        else:
            self.silent_frames += 1
        if speech and len(self.segment) >= self.max_frames * FRAME_BYTES:
            self._cancel()
            self._clear_segment()
            self.blocked = True  # Never execute a clipped tail as a new command.
            self.metrics["last_reason"] = "utterance_too_long"
            self.final = {"text": ""}
            return
        if len(self.segment) >= (self.max_frames + 125) * FRAME_BYTES:
            # A congested worker must never grow a silent PCM tail indefinitely.
            self._cancel()
            self._clear_segment()
            self.metrics["last_reason"] = "recognizer_busy"
            self.final = {"text": ""}
            return
        if self.silent_frames >= self.decode_frames and self.pending is None:
            if self.speech_frames < 4:
                # Do not shorten the separation between a quiet prefix and a
                # continuation just because speculative decoding starts early.
                if self.silent_frames >= self.endpoint_frames:
                    self._clear_segment()
                return
            tail = max(0, self.silent_frames - 5) * FRAME_BYTES
            pcm = bytes(self.segment[:-tail] if tail else self.segment)
            future = self.submit(pcm)
            if future is not None:
                self.pending = (future, self.revision, self.clock())
                self.metrics.update(segment_ms=len(pcm) / 32.0, last_reason="finalizing")
            else:
                self.metrics["last_reason"] = "recognizer_busy"

    def AcceptWaveform(self, audio):
        if self.closed:
            raise RuntimeError("Recognizer is closed")
        preview_final = self.preview.AcceptWaveform(audio)
        provisional = json.loads(self.preview.Result() if preview_final else self.preview.PartialResult())
        text = provisional.get("text" if preview_final else "partial", "")
        if text:
            self.partial = str(text)
        self.remaining.extend(audio)
        self.received_samples += len(audio) // 2
        while len(self.remaining) >= FRAME_BYTES:
            frame = bytes(self.remaining[:FRAME_BYTES])
            del self.remaining[:FRAME_BYTES]
            self.frame_end_sample = self.received_samples - len(self.remaining) // 2
            self._frame(frame)
        if self.pending is not None and self.remaining:
            # 200 ms network packets do not align with 32 ms VAD frames. Inspect
            # all received speech before committing a monetary/accept command.
            if self.vad.peek(bytes(self.remaining)) >= 0.35:
                self._cancel()
        if self.pending is not None:
            future, revision, created = self.pending
            if future.done() and self.silent_frames >= self.endpoint_frames:
                result = future.result()
                # A timely result can be collected late because of networking
                # or a busy HTTP worker. Budget the actual job, not the next
                # packet's arrival; resumed speech above still revokes it.
                completed = result.get("completed_at")
                elapsed = (result["inference_ms"] + result["queue_ms"]) / 1000
                if completed is not None:
                    # The worker may start before _submit returns to this
                    # thread; never lose its actual queue+compute duration.
                    elapsed = max(elapsed, completed - created)
                if elapsed > 4.0:
                    self._cancel()
                    raise TimeoutError("Speech inference exceeded its time budget")
                self.pending = None
                if revision == self.revision:
                    self.metrics.update(inference_ms=result["inference_ms"], queue_ms=result["queue_ms"],
                                        last_reason="recognized" if result["text"] else "no_speech")
                    self.metrics["wake_rechecked"] = bool(result.get("wake_rechecked"))
                    self.metrics["wake_recovered"] = bool(result.get("wake_recovered"))
                    self.final = {"text": result["text"],
                                  "speech_end_audio_s": self.last_speech_end_sample / SAMPLE_RATE}
                    self._clear_segment()
            elif not future.done() and self.clock() - created > 4.0:
                self._cancel()
                raise TimeoutError("Speech inference exceeded its time budget")
        return self.final is not None

    def PartialResult(self):
        return json.dumps({"partial": self.partial}, ensure_ascii=False)

    def Result(self):
        result = self.final or {"text": ""}
        self.final = None
        return json.dumps(result, ensure_ascii=False)


class QualityRecognizerFactory:
    def __init__(self, engine="gigaam-v4", model_path=None, root=MODEL_ROOT):
        self.engine, self.root = engine, Path(root)
        self.preview = VoskRecognizerFactory(model_path)
        threads = max(1, min(8, int(os.environ.get("DRIVE_VOICE_THREADS", "3"))))
        self.transcriber = CommandTranscriber("gigaam-v4" if engine == "hybrid" else engine, self.root, threads)
        self.reply_transcriber = (CommandTranscriber("gigaam-v3", self.root, threads)
                                  if engine == "hybrid" else self.transcriber)
        self.vad_session = None
        self.lock = threading.Lock()
        self.jobs = queue.Queue(maxsize=3)
        self.job_lock = threading.Lock()
        self.worker = None
        self.closed = False
        self.error = None
        self.warmed = False

    def warmup(self):
        try:
            with self.lock:
                if self.closed:
                    raise RuntimeError("Voice model factory closed")
                if self.warmed:
                    return
                self.transcriber.load()
                if self.reply_transcriber is not self.transcriber:
                    self.reply_transcriber.load()
                if self.vad_session is None:
                    import onnxruntime as ort

                    path = self.root / "silero-vad" / "silero_vad.onnx"
                    if not path.is_file():
                        raise HTTPException(503, "Модель выделения речи не установлена. Запустите scripts/setup_voice.py.")
                    options = ort.SessionOptions()
                    options.intra_op_num_threads = options.inter_op_num_threads = 1
                    self.vad_session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
                self.preview()  # Load the shared wake model before the first command.
                self.error = None
                self.warmed = True
        except Exception as exc:
            self.error = str(getattr(exc, "detail", exc))
            raise

    def status(self):
        return {"engine": self.engine, "ready": self.warmed and not self.closed and self.error is None,
                "error": self.error}

    def _submit(self, pcm, mode="wake", preview_text=""):
        with self.job_lock:
            if self.closed:
                return None
            future = Future()
            try:
                transcriber = self.reply_transcriber if mode == "smart_reply" else self.transcriber
                self.jobs.put_nowait((future, pcm, time.monotonic(), transcriber, mode, str(preview_text)[:500]))
            except queue.Full:
                return None
            if self.worker is None:
                self.worker = threading.Thread(target=self._work, name="voice-final", daemon=True)
                self.worker.start()
            return future

    def _work(self):
        while not self.closed:
            try:
                future, pcm, queued, transcriber, mode, preview_text = self.jobs.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                if self.closed:
                    future.cancel()
                if not future.set_running_or_notify_cancel():
                    continue
                started = time.monotonic()
                if started - queued > 2.5:
                    raise TimeoutError("Speech recognition queue is full")
                text = transcriber.transcribe(DECODE_PADDING + pcm + DECODE_PADDING)
                rechecked = recovered = False
                candidate = wake_recheck_span(text, preview_text) if mode == "wake" else None
                if (self.engine == "hybrid" and candidate is not None
                        and len(pcm) <= SAMPLE_RATE * 2 * 8
                        and time.monotonic() - queued < 2.75):
                    # Run once inside this same worker, never enqueue a nested
                    # future. The original four-second total job budget applies.
                    rechecked = True
                    try:
                        verification = self.reply_transcriber.transcribe(DECODE_PADDING + pcm + DECODE_PADDING)
                    except Exception:
                        # Optional rechecking must fail closed, not synthesize
                        # an address from Vosk or hide a working v4 transcript.
                        verification = ""
                    corrected = restore_wake_prefix(text, candidate, verification)
                    recovered = corrected != text
                    text = corrected
                completed = time.monotonic()
                if completed - queued > 4.0:
                    raise TimeoutError("Speech inference exceeded its time budget")
                future.set_result({"text": text, "inference_ms": (completed - started) * 1000,
                                   "completed_at": completed,
                                   "wake_rechecked": rechecked, "wake_recovered": recovered,
                                   "queue_ms": (started - queued) * 1000})
            except Exception as exc:
                future.set_exception(exc)
            finally:
                self.jobs.task_done()
                del pcm  # Do not keep the previous utterance while idle.

    def _create(self, mode):
        try:
            self.warmup()
            decoder = self.reply_transcriber if mode == "smart_reply" else self.transcriber
            recognizer = None
            def submit(pcm):
                return self._submit(pcm, mode, recognizer.partial)
            recognizer = QualityRecognizer(self.preview(), SileroStream(self.vad_session),
                                           submit, engine=decoder.engine, mode=mode)
            return recognizer
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(503, "Не удалось загрузить точное распознавание. Проверьте scripts/setup_voice.py и зависимости.") from exc

    def __call__(self):
        return self._create("wake")

    def create_smart_reply(self):
        # Free-form acoustics retain negations and amounts; the action parser
        # still limits commands to those allowed by the active smart offer.
        return self._create("smart_reply")

    def close(self):
        with self.job_lock:
            self.closed = True
            while True:
                try:
                    future, *_ = self.jobs.get_nowait()
                except queue.Empty:
                    break
                future.cancel()
                self.jobs.task_done()


def create_recognizer_factory(model_path=None):
    engine = os.environ.get("DRIVE_VOICE_ENGINE", "auto").lower()
    if engine not in {"auto", "hybrid", "vosk", "gigaam-v4", "gigaam-v3"}:
        raise ValueError("DRIVE_VOICE_ENGINE: auto, hybrid, vosk, gigaam-v4 or gigaam-v3")
    if engine == "auto":
        engine = next((name for name in ("hybrid", "gigaam-v4", "gigaam-v3") if model_ready(MODEL_ROOT, name)), "vosk")
    if engine == "vosk":
        logging.getLogger(__name__).info("Voice engine: Vosk legacy; setup_voice.py installs accurate recognition")
        return VoskRecognizerFactory(model_path)
    return QualityRecognizerFactory(engine, model_path)
