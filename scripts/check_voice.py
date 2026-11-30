"""Exercise the real wake/ASR pipeline with a local WAV; audio stays on this PC.

Example: .venv/Scripts/python.exe scripts/check_voice.py runs/voice-check/wake_command.wav
Use a Russian recording saying 'Эй, драйви' followed by a question. Silence is
appended only for the offline test to flush the speech recognizer's endpoint.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import wave

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from driver_demand.backend.voice import (
    SAMPLE_RATE,
    VoiceSessions,
    VoskRecognizerFactory,
)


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
    args = parser.parse_args()
    manager = VoiceSessions(VoskRecognizerFactory())
    sid = manager.create("local-probe")["session_id"]
    audio = wav_to_pcm(args.wav) + bytes(SAMPLE_RATE * 2 * 2)
    events = []
    previous = None
    for sequence, offset in enumerate(range(0, len(audio), 16000)):
        result = manager.feed(
            sid, "local-probe", sequence, audio[offset : offset + 16000]
        )
        signature = (result["heard"], result["state"], result["command"])
        if signature != previous:
            events.append(result)
            previous = signature
    report = {
        "source": str(args.wav),
        "sample_rate": SAMPLE_RATE,
        "commands": [item["command"] for item in events if item["command"]],
        "events": events,
    }
    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized, encoding="utf-8")
    print(serialized)
    manager.close(sid, "local-probe")
    if args.expect_command and not report["commands"]:
        raise SystemExit("The wake phrase did not produce a final command")


if __name__ == "__main__":
    main()
