"""Warm local SAPI synthesis for the recorded-shift assistant.

One hidden process owns the voice. Text is synthesized only after a causal
decision (or for fixed, data-independent acknowledgements during preparation).
Synthesis is not speech and never writes a row to log.csv.
"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import queue
import subprocess
import sys
import threading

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
        if destination.is_file() and destination.stat().st_size > 44:
            return destination
        temporary = destination.with_suffix('.rendering.wav')
        try:
            self._open()
            self.process.stdin.write(json.dumps({"id": digest, "text": text, "path": str(temporary)}, ensure_ascii=False) + "\n")
            self.process.stdin.flush()
            result = self.lines.get(timeout=20)
            if result.get("id") != digest or not result.get("ok") or not temporary.is_file() or temporary.stat().st_size <= 44:
                raise DataError(result.get("error", "Не удалось синтезировать фразу"))
            temporary.replace(destination)
            self.error = None
            return destination
        except Exception as exc:
            self.error = str(exc)
            self.ready = False
            if self.process is not None and self.process.poll() is None:
                self.process.terminate()
            raise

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
