"""Create reproducible local SAPI audio for optional voice integration checks."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from driver_demand.speech import synthesize


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "runs/voice-check")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    phrases = {
        "no_wake": "Где выгодный район поблизости?",
        "wake_command": "Эй, драйви, где выгодный район поблизости?",
        "wake_break": "Эй, драйви, мне пора сделать перерыв?",
    }
    for name, text in phrases.items():
        destination = args.output / f"{name}.wav"
        if destination.exists():
            print(f"Keeping existing recording: {destination}")
        else:
            synthesize(text, destination)
            print(f"Created SAPI recording: {destination}")
    print(
        "These synthetic recordings exercise the transport and recognizer; test a real phone microphone separately."
    )


if __name__ == "__main__":
    main()
