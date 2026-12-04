"""Warm local SAPI synthesis for the recorded-shift assistant.

One hidden process owns the voice. Text is synthesized only after a causal
decision (or for fixed, data-independent acknowledgements during preparation).
Synthesis is not speech and never writes a row to log.csv.
"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
import json
import math
from pathlib import Path
import queue
import subprocess
import sys
import threading
import wave

from ..data import DataError


class RecordedSpeechSynthesizer:
    def __init__(self, directory, *, process_factory=subprocess.Popen):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.process_factory = process_factory
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="recorded-tts")
        self.lock = threading.Lock()
        self.process = None
        self.lines = queue.Queue()
        self.pending = {}
        self.ready = False
        self.error = None
        self.closed = False

    def _open(self):
        if self.process is not None and self.process.poll() is None:
            return
        if sys.platform != "win32":
            raise DataError("Для озвучки записи нужен Windows с русским голосом SAPI")
        script = Path(__file__).resolve().parents[2] / "scripts/recorded_tts.ps1"
        self.process = self.process_factory(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", bufsize=1,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        current = self.process
        self.lines = output = queue.Queue()
        def read():
            for line in current.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                output.put(message)
            output.put({"error": "Процесс синтеза завершился"})
        threading.Thread(target=read, name="recorded-tts-output", daemon=True).start()
        greeting = self.lines.get(timeout=20)
        if not greeting.get("ready"):
            raise DataError(greeting.get("error", "Русский голос SAPI не готов"))
        self.ready = True

    def _render(self, text):
        if self.closed:
            raise RuntimeError("Speech synthesizer closed")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        destination = self.directory / (digest + ".wav")
        if self._read_timing(destination, text) is not None:
            return destination
        temporary = destination.with_suffix('.rendering.wav')
        timing_path = self._timing_path(destination)
        temporary_timing = timing_path.with_suffix('.rendering.json')
        try:
            self._open()
            self.process.stdin.write(json.dumps({"id": digest, "text": text, "path": str(temporary)}, ensure_ascii=False) + "\n")
            self.process.stdin.flush()
            result = self.lines.get(timeout=20)
            if result.get("id") != digest or not result.get("ok") or not temporary.is_file() or temporary.stat().st_size <= 44:
                raise DataError(result.get("error", "Не удалось синтезировать фразу"))
            with wave.open(str(temporary), 'rb') as stream:
                duration_ms = stream.getnframes() * 1000 / stream.getframerate()
            timing = {'version': 1, 'source': 'System.Speech.SpeakProgress',
                      'text_sha256': digest,
                      'audio_sha256': hashlib.sha256(temporary.read_bytes()).hexdigest(),
                      'duration_ms': duration_ms, 'words': result.get('words')}
            if not self._valid_timing(timing, text):
                raise DataError('Синтезатор не вернул корректные временные метки слов')
            temporary_timing.write_text(json.dumps(timing, ensure_ascii=False), encoding='utf-8')
            temporary.replace(destination)
            temporary_timing.replace(timing_path)
            self.error = None
            return destination
        except Exception as exc:
            self.error = str(exc)
            self.ready = False
            if self.process is not None and self.process.poll() is None:
                self.process.terminate()
            raise
        finally:
            temporary.unlink(missing_ok=True)
            temporary_timing.unlink(missing_ok=True)

    @staticmethod
    def _timing_path(path):
        return Path(path).with_suffix('.timing.json')

    @staticmethod
    def _valid_timing(value, text):
        if not isinstance(value, dict) or value.get('version') != 1 or value.get('source') != 'System.Speech.SpeakProgress':
            return False
        if value.get('text_sha256') != hashlib.sha256(text.encode('utf-8')).hexdigest():
            return False
        duration = value.get('duration_ms')
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
            return False
        words = value.get('words')
        if not isinstance(words, list) or not words:
            return False
        units = len(text.encode('utf-16-le')) // 2
        previous_ms, previous_start, previous_end = -1, -1, -1
        for word in words:
            if not isinstance(word, dict):
                return False
            start, count, position = word.get('character_position'), word.get('character_count'), word.get('audio_position_ms')
            if (isinstance(start, bool) or not isinstance(start, int) or start < 0 or
                    isinstance(count, bool) or not isinstance(count, int) or count <= 0 or start + count > units or
                    isinstance(position, bool) or not isinstance(position, (int, float)) or
                    not math.isfinite(position) or position < previous_ms or position < 0 or position > duration + 1):
                return False
            # A number can produce multiple spoken words with the same source span.
            # Other overlapping/backwards source ranges cannot confirm a literal prefix.
            if start < previous_end and (start != previous_start or start + count != previous_end):
                return False
            try:
                text.encode('utf-16-le')[:start * 2].decode('utf-16-le')
                text.encode('utf-16-le')[:(start + count) * 2].decode('utf-16-le')
            except UnicodeDecodeError:
                return False
            previous_ms, previous_start, previous_end = position, start, start + count
        return True

    @classmethod
    def _read_timing(cls, path, text):
        path = Path(path)
        try:
            value = json.loads(cls._timing_path(path).read_text(encoding='utf-8'))
            if not cls._valid_timing(value, text):
                return None
            if value.get('audio_sha256') != hashlib.sha256(path.read_bytes()).hexdigest():
                return None
            return value
        except (OSError, ValueError, TypeError):
            return None

    def spoken_prefix(self, path, text, position_ms):
        """Return only words whose following distinct source word has begun.

        SAPI offsets are UTF-16 code units, not Python code points. Several
        spoken words may share one numeric source span (e.g. "250"). Never
        claim that whole span until the next distinct word starts. The last
        word is confirmed only by the client's successful completion event,
        handled by the caller; duration/character proportions are not used.
        """
        if (isinstance(position_ms, bool) or not isinstance(position_ms, (int, float)) or
                not math.isfinite(position_ms) or position_ms < 0):
            return ''
        timing = self._read_timing(path, text)
        if timing is None:
            return ''
        confirmed_end, previous = 0, None
        for word in timing['words']:
            if word['audio_position_ms'] > position_ms:
                break
            span = (word['character_position'], word['character_count'])
            if previous is not None and span != previous:
                confirmed_end = previous[0] + previous[1]
            previous = span
        return text.encode('utf-16-le')[:confirmed_end * 2].decode('utf-16-le').strip()

    def submit(self, text):
        text = str(text).strip()
        if not text or len(text) > 500:
            raise ValueError("Фраза должна содержать от 1 до 500 символов")
        with self.lock:
            if self.closed:
                raise RuntimeError("Speech synthesizer closed")
            existing = self.pending.get(text)
            if existing is not None and not existing.cancelled() and not (existing.done() and existing.exception()):
                return existing
            # A bounded queue prevents an unseen backlog from narrating old orders.
            if sum(not item.done() for item in self.pending.values()) >= 8:
                raise RuntimeError("Очередь озвучки занята")
            future = self.pool.submit(self._render, text)
            self.pending[text] = future
            if len(self.pending) > 256:
                for key in list(self.pending):
                    if key != text and self.pending[key].done():
                        del self.pending[key]
                        break
            return future

    def warmup(self):
        # Cached WAVs do not prove that the local voice is available this run.
        self.pool.submit(self._open).result(timeout=25)
        for text in ("Взял.", "Пропускаю.", "Поездка отмечена завершённой.", "Уточните заказ и сумму."):
            self.submit(text).result(timeout=25)

    def close(self):
        self.closed = True
        if self.process is not None and self.process.poll() is None:
            try:
                self.process.stdin.close()
                self.process.wait(timeout=2)
            except Exception:
                self.process.terminate()
        self.pool.shutdown(wait=False, cancel_futures=True)
