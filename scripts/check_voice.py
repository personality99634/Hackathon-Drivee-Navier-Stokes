"""Exercise the real wake/ASR pipeline with a local WAV; audio stays on this PC.

Example: .venv/Scripts/python.exe scripts/check_voice.py runs/voice-check/wake_command.wav
Use a Russian recording saying 'Эй, драйви' followed by a question. Silence is
appended only for the offline test to flush the speech recognizer's endpoint.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
import time
import wave

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from driver_demand.backend.voice import (
    SAMPLE_RATE,
    VoiceSessions,
)
from driver_demand.backend.voice_recognition import create_recognizer_factory


CHUNK_BYTES = 6400  # 200 ms, matching the Android capture packets.
FLUSH_BYTES = SAMPLE_RATE * 2 * 2
ENGINES = ("auto", "hybrid", "vosk", "gigaam-v4", "gigaam-v3")


def probe_factory(engine=None):
    """Use the server's selection, with a temporary CLI-only override."""
    if engine is None:
        return create_recognizer_factory()
    if engine not in ENGINES:
        raise ValueError("Unknown voice engine")
    previous = os.environ.get("DRIVE_VOICE_ENGINE")
    try:
        os.environ["DRIVE_VOICE_ENGINE"] = engine
        return create_recognizer_factory()
    finally:
        if previous is None:
            os.environ.pop("DRIVE_VOICE_ENGINE", None)
        else:
            os.environ["DRIVE_VOICE_ENGINE"] = previous


def _check_deadline(deadline, clock):
    remaining = deadline - clock()
    if remaining <= 0:
        raise TimeoutError("Voice probe exceeded its time budget")
    return remaining


def _wait_pending(recognizer, deadline, clock, sleep):
    pending = getattr(recognizer, "pending", None)
    if pending is None:
        return
    future, _, created = pending
    # Match the recognizer's four-second budget; do not extend a voice session
    # merely because prerecorded PCM was supplied faster than real time.
    until = min(deadline, created + 4.0)
    while not future.done():
        remaining = until - clock()
        if remaining <= 0:
            raise TimeoutError("Speech inference exceeded its time budget")
        sleep(min(0.02, remaining))


def run_probe(audio, *, engine=None, factory=None, timeout_seconds=30.0,
              clock=time.monotonic, sleep=time.sleep):
    """Return recognition events through the real wake gate, always releasing it.

    Waiting observes the local pending job only. Its result is consumed by the
    next ordinary VoiceSessions.feed call, never by bypassing the wake gate.
    Clock/sleep/factory injection keeps the offline lifecycle testable without
    microphones, models, a running server, or real-time waits.
    """
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be finite and positive")
    if len(audio) % 2:
        raise ValueError("PCM16 audio must contain complete samples")
    selected = factory if factory is not None else probe_factory(engine)
    manager = VoiceSessions(selected, clock=clock)
    events, previous, sequence = [], None, 0
    deadline = clock() + timeout_seconds
    try:
        sid = manager.create("local-probe")["session_id"]
        # This is an in-process diagnostic, not another recognition entry point.
        recognizer = manager.sessions[sid].recognizer

        def feed(chunk):
            nonlocal previous, sequence
            _check_deadline(deadline, clock)
            result = manager.feed(sid, "local-probe", sequence, chunk)
            _check_deadline(deadline, clock)
            sequence += 1
            diagnostics = result.get("diagnostics", {})
            signature = (result["heard"], result["state"], result["command"],
                         diagnostics.get("last_reason"), diagnostics.get("pending"),
                         result.get("reason"))
            if signature != previous:
                events.append(result)
                previous = signature
            return result

        result = {}
        for offset in range(0, len(audio), CHUNK_BYTES):
            result = feed(audio[offset:offset + CHUNK_BYTES])

        flushed = 0
        while True:
            pending = getattr(recognizer, "pending", None)
            busy = result.get("diagnostics", {}).get("last_reason") == "recognizer_busy"
            if flushed >= FLUSH_BYTES and pending is None and not busy:
                break
            _check_deadline(deadline, clock)
            if pending is not None:
                _wait_pending(recognizer, deadline, clock, sleep)
            elif busy:
                # Let the bounded decoder queue drain before retrying with PCM.
                sleep(min(0.2, _check_deadline(deadline, clock)))
            result = feed(bytes(CHUNK_BYTES))
            flushed += CHUNK_BYTES
        return {
            "sample_rate": SAMPLE_RATE,
            "engine": getattr(selected, "engine", "vosk"),
            "commands": [item["command"] for item in events if item["command"]],
            "events": events,
        }
    finally:
        manager.shutdown()


def wav_to_pcm(path):
    with wave.open(str(path), "rb") as source:
        if source.getsampwidth() != 2 or source.getcomptype() != "NONE":
            raise ValueError("The probe accepts uncompressed PCM16 WAV files")
        sample_rate = source.getframerate()
        channels = source.getnchannels()
        samples = np.frombuffer(
            source.readframes(source.getnframes()), dtype="<i2"
        ).astype(np.float64)
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    if sample_rate != SAMPLE_RATE:
        size = int(round(len(samples) * SAMPLE_RATE / sample_rate))
        samples = np.interp(
            np.arange(size) * sample_rate / SAMPLE_RATE,
            np.arange(len(samples)),
            samples,
        )
    return np.clip(samples, -32768, 32767).astype("<i2").tobytes()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wav", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--expect-command", action="store_true")
    parser.add_argument("--engine", choices=ENGINES,
                        help="Override DRIVE_VOICE_ENGINE for this probe only")
    parser.add_argument("--timeout", type=float, default=30.0,
                        help="Maximum probe processing/wait time in seconds (default: 30)")
    args = parser.parse_args()
    report = {
        "source": str(args.wav),
        **run_probe(wav_to_pcm(args.wav), engine=args.engine, timeout_seconds=args.timeout),
    }
    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized, encoding="utf-8")
    print(serialized)
    if args.expect_command and not report["commands"]:
        raise SystemExit("The wake phrase did not produce a final command")


if __name__ == "__main__":
    main()
