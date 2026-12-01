"""Check batched PCM and lost-response retries against local HTTP and real Vosk.

Prepare synthetic Russian WAV fixtures with scripts/make_voice_fixtures.py first.
Uses a separate server/database; no microphone recording or order action occurs.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from driver_demand.server_control import ServerController
from scripts.check_voice import wav_to_pcm


def main():
    fixtures = {
        name: ROOT / f"runs/voice-check/{name}.wav"
        for name in ("no_wake", "wake_command", "wake_break")
    }
    for path in fixtures.values():
        if not path.is_file():
            raise RuntimeError("Run scripts/make_voice_fixtures.py first")
    controller = ServerController(
        ROOT, port=8012, database=ROOT / "data/panel-check/automatic.sqlite3"
    )
    if controller.port_open():
        raise RuntimeError("Port 8012 is occupied; no existing server was touched")
    report = {
        "scope": "isolated HTTP server and real local Vosk",
        "audio_source": "synthetic Russian SAPI fixtures, not Android microphone",
        "checks": [],
    }
    try:
        controller.start()
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            state = controller.status()
            if state["state"] == "running":
                break
            if state["state"] in {"stopped", "unavailable"}:
                raise RuntimeError(state.get("message", "Server failed to start"))
            time.sleep(1)
        else:
            raise RuntimeError("Server startup timed out")
        with httpx.Client(base_url=controller.base, timeout=90, trust_env=False) as client:
            response = client.post("/demo/connect", json={
                "driver_id": "23358", "pairing_code": controller.config["pairing_code"]
            })
            response.raise_for_status()
            client.headers["Authorization"] = "Bearer " + response.json()["access_token"]
            before = client.get("/demo/simulation")
            before.raise_for_status()
            baselines = {}
            for name, path in fixtures.items():
                raw = wav_to_pcm(path) + bytes(64000)
                for pattern in ([1], [4], [1, 2, 4, 3]):
                    response = client.post("/me/voice/sessions", json={})
                    response.raise_for_status()
                    sid = response.json()["session_id"]
                    commands, utterances, sizes, elapsed = [], [], [], []
                    offset = sequence = retries = 0
                    try:
                        while offset < len(raw):
                            size = pattern[sequence % len(pattern)] * 16000
                            pcm = raw[offset:offset + size]
                            url = f"/me/voice/sessions/{sid}/audio?sequence={sequence}"
                            started = time.perf_counter()
                            response = client.post(url, content=pcm, headers={
                                "Content-Type": "application/octet-stream"
                            })
                            response.raise_for_status()
                            result = response.json()
                            elapsed.append(time.perf_counter() - started)
                            assert result["next_sequence"] == sequence + 1
                            # The server processed the request, but the client lost its
                            # reply. Repeating the same bytes must return the same result.
                            if sequence == 1 or result.get("command"):
                                repeated = client.post(url, content=pcm, headers={
                                    "Content-Type": "application/octet-stream"
                                })
                                repeated.raise_for_status()
                                assert repeated.json() == result
                                retries += 1
                            if result.get("command"):
                                commands.append(result["command"])
                                utterances.append(result["utterance_id"])
                            sizes.append(len(pcm))
                            offset += len(pcm)
                            sequence += 1
                        assert not commands if name == "no_wake" else len(commands) == 1
                        if name in baselines:
                            assert commands == baselines[name], (name, pattern, commands)
                        else:
                            baselines[name] = commands
                        assert len(set(utterances)) == len(utterances)
                        report["checks"].append({
                            "fixture": name, "frames_per_request": pattern,
                            "requests": sequence, "retried_responses": retries,
                            "max_pcm_bytes": max(sizes), "commands": commands,
                            "max_response_seconds": round(max(elapsed), 3),
                        })
                    finally:
                        client.delete(f"/me/voice/sessions/{sid}").raise_for_status()
            after = client.get("/demo/simulation")
            after.raise_for_status()
            assert before.json() == after.json()
        output = ROOT / "runs/voice-transport"
        output.mkdir(parents=True, exist_ok=True)
        (output / "http-vosk.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(report, ensure_ascii=True, indent=2), flush=True)
        print("PASS: batched recognition, stable wake gate, idempotent retries", flush=True)
    finally:
        if controller.status()["state"] == "running":
            controller.stop()


if __name__ == "__main__":
    main()
