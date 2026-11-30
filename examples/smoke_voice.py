"""Real HTTP voice -> semantic router -> forecast -> WAV smoke check.

Use the isolated demo server. This creates a demo driver, does not accept rides,
does not change the simulated clock, and never writes an access token to disk.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
from pathlib import Path
import sys
import time
import wave

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.check_voice import wav_to_pcm


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", default="http://127.0.0.1:8000")
    parser.add_argument("--pairing-code", required=True)
    parser.add_argument("--driver", default="23359")
    args = parser.parse_args()
    output = ROOT / "runs/voice_demo"
    output.mkdir(parents=True, exist_ok=True)
    report = {
        "server": args.server,
        "driver": args.driver,
        "microphone_source": "Windows Russian SAPI WAV, not Android microphone",
        "training_performed": False,
        "started_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with httpx.Client(base_url=args.server, timeout=90, trust_env=False) as client:

        def post(path, **kwargs):
            response = client.post(path, **kwargs)
            response.raise_for_status()
            return response

        connected = post(
            "/demo/connect",
            json={"driver_id": args.driver, "pairing_code": args.pairing_code},
        ).json()
        client.headers["Authorization"] = "Bearer " + connected["access_token"]
        report["session"] = client.get("/demo/session").json()
        transcript = []
        for name in ("no_wake", "wake_command", "wake_break"):
            session = post("/me/voice/sessions", json={}).json()["session_id"]
            raw = wav_to_pcm(ROOT / f"runs/voice-check/{name}.wav") + bytes(64000)
            events = []
            for sequence, start in enumerate(range(0, len(raw), 16000)):
                response = post(
                    f"/me/voice/sessions/{session}/audio?sequence={sequence}",
                    content=raw[start : start + 16000],
                    headers={"Content-Type": "application/octet-stream"},
                ).json()
                if response["wake_detected"] or response["command"]:
                    events.append(response)
            client.delete(f"/me/voice/sessions/{session}").raise_for_status()
            commands = [e["command"] for e in events if e["command"]]
            assert (not commands) if name == "no_wake" else len(commands) == 1, (
                name,
                events,
            )
            transcript.append({"probe": name, "events": events, "commands": commands})
        report["voice"] = transcript
        text = transcript[1]["commands"][0]
        result = post("/me/assistant", json={"action": "auto", "text": text}).json()
        assert result["action"] == "waiting_zone", result
        assert result["routing"]["method"] == "nearest_cosine_example"
        report["spoken_request_result"] = result
        audio = post("/me/speech", json={"text": result["speech_text"]}).content
        (output / "answer.wav").write_bytes(audio)
        with wave.open(io.BytesIO(audio), "rb") as source:
            report["answer_audio"] = {
                "bytes": len(audio),
                "seconds": source.getnframes() / source.getframerate(),
                "sample_rate": source.getframerate(),
                "channels": source.getnchannels(),
            }
        order = client.get("/demo/orders").json()["orders"][0]
        cases = [
            ("waiting_zone", "Где мне лучше ждать клиентов?", {}),
            ("shift_plan", "Подскажи время начала и окончания смены", {}),
            ("orders", "Какие из доступных заказов выгоднее?", {}),
            (
                "bid",
                "Какую цену мне предложить пассажиру?",
                {"order_id": order["order_id"]},
            ),
            (
                "after_dropoff",
                "Куда поехать после высадки пассажира?",
                {
                    "dropoff_zone": order["to_zone"],
                    "dropoff_ts": order["estimated_dropoff_ts"],
                },
            ),
            ("break", "Мне пора сделать перерыв и отдохнуть?", {}),
            ("daily_report", "Покажи мои итоги за сегодня", {}),
        ]
        report["functions"] = []
        for action, question, context in cases:
            answer = post("/me/assistant", json={"text": question, **context}).json()
            report["functions"].append(
                {"expected": action, "question": question, "answer": answer}
            )
        for question in ("Какую цену предложить пассажиру?", "Включи музыку", "  "):
            answer = post("/me/assistant", json={"text": question}).json()
            report.setdefault("clarifications", []).append(
                {"question": question, "answer": answer}
            )
            assert answer["action"] == "clarify", answer
        downloaded = client.get("/demo/app.apk")
        downloaded.raise_for_status()
        built = (
            ROOT / "android/app/build/outputs/apk/debug/app-debug.apk"
        ).read_bytes()
        assert (
            hashlib.sha256(downloaded.content).digest()
            == hashlib.sha256(built).digest()
        )
        gradle = (ROOT / "android/app/build.gradle").read_text(encoding="utf-8")
        report["apk"] = {
            "bytes": len(built),
            "sha256": hashlib.sha256(built).hexdigest(),
            "download_matches_build": True,
            "versionCode": int(re.search(r"versionCode\s+(\d+)", gradle).group(1)),
            "versionName": re.search(r"versionName\s+'([^']+)'", gradle).group(1),
            "android_device_test": "not_run_no_device",
        }
    report["all_seven_correct"] = all(
        row["expected"] == row["answer"]["action"] for row in report["functions"]
    )
    (output / "http_smoke.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "voice_commands": [r["commands"] for r in transcript],
                "spoken_action": result["action"],
                "all_seven_correct": report["all_seven_correct"],
                "apk": report["apk"],
                "report": str(output / "http_smoke.json"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if not report["all_seven_correct"]:
        raise SystemExit(
            "A supported sample required clarification or routed incorrectly; inspect report"
        )


if __name__ == "__main__":
    main()
