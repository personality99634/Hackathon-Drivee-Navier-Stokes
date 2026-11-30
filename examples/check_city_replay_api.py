"""Exercise real replay, models, speech and interventions on an isolated copy."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import wave

from fastapi.testclient import TestClient
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from examples.check_city_replay import sha
from driver_demand.backend.demo_api import create_demo_app, prepare_demo_database
from scripts.check_voice import wav_to_pcm


def main():
    (ROOT / ".tools").mkdir(parents=True, exist_ok=True)
    source = ROOT / "data/server/city-v1.sqlite3"
    raw = ROOT / "data/raw/drivee_case_data/data"
    models = ROOT / "artifacts/city-v1"
    paths = [
        source,
        *(raw / name for name in ("orders.csv", "bids.csv", "shifts.csv")),
        *(models / name for name in ("city.pt", "pricing.pt")),
    ]
    hashes = {str(path.relative_to(ROOT)): sha(path) for path in paths}
    report = {
        "scope": "isolated temporary copy; real CSV and model weights",
        "hashes_before": hashes,
        "android_microphone_test": "not_run",
    }
    output = ROOT / "runs/replay_demo"
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="replay-api-smoke-", dir=ROOT / ".tools"
    ) as directory:
        database = prepare_demo_database(source, Path(directory) / "demo.sqlite3")
        app = create_demo_app(
            database, models, "123456", worker_interval=0, replay=True
        )
        with TestClient(app) as client:

            def post(path, body):
                response = client.post(path, json=body)
                response.raise_for_status()
                return response.json()

            auth = post(
                "/demo/connect", {"driver_id": "23357", "pairing_code": "123456"}
            )
            client.headers["Authorization"] = "Bearer " + auth["access_token"]
            control = post(
                "/demo/simulation",
                {"at": "2025-12-01 00:00:30", "running": False, "speed": 1},
            )
            post("/demo/state", {"status": "available", "zone": "37"})
            report["initial_simulation"] = control
            order = next(
                row
                for row in client.get("/demo/orders").json()["orders"]
                if row["source_order_id"] == "1695479"
            )
            assert (
                order["offered_price"] == 210
                and order["created_ts"] == "2025-12-01 00:00:14"
            )
            quote = post(
                "/me/assistant", {"action": "bid", "order_id": order["order_id"]}
            )
            assert order["ai_recommended_price"] == quote["recommended_price"]
            assert quote["retrospective_demo"] is True
            report["order_before_claim"] = order
            report["price_quote"] = quote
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
                ("daily_report", "Покажи мои итоги за сегодня", {"date": "2025-12-01"}),
            ]
            report["functions"] = []
            for expected, text, context in cases:
                answer = post("/me/assistant", {"text": text, **context})
                assert answer["action"] == expected, (expected, answer)
                assert answer["retrospective_demo"] is True
                assert answer["routing"]["method"] == "nearest_cosine_example"
                report["functions"].append(
                    {"expected": expected, "question": text, "answer": answer}
                )
            print("Seven semantic assistant functions passed", flush=True)
            report["voice"] = []
            for name in ("no_wake", "wake_command", "wake_break"):
                voice = post("/me/voice/sessions", {})["session_id"]
                pcm = wav_to_pcm(ROOT / f"runs/voice-check/{name}.wav") + bytes(64000)
                events = []
                for sequence, start in enumerate(range(0, len(pcm), 16000)):
                    response = client.post(
                        f"/me/voice/sessions/{voice}/audio?sequence={sequence}",
                        content=pcm[start : start + 16000],
                        headers={"Content-Type": "application/octet-stream"},
                    )
                    response.raise_for_status()
                    event = response.json()
                    if event["wake_detected"] or event["command"]:
                        events.append(event)
                client.delete(f"/me/voice/sessions/{voice}").raise_for_status()
                commands = [event["command"] for event in events if event["command"]]
                assert (not commands) if name == "no_wake" else len(commands) == 1
                report["voice"].append(
                    {
                        "source": "existing Windows SAPI fixture, not phone microphone",
                        "probe": name,
                        "commands": commands,
                        "events": events,
                    }
                )
            speech_request = report["voice"][1]["commands"][0]
            spoken_answer = post("/me/assistant", {"text": speech_request})
            assert spoken_answer["action"] == "waiting_zone"
            speech = client.post(
                "/me/speech", json={"text": spoken_answer["speech_text"]}
            )
            speech.raise_for_status()
            (output / "voice_answer.wav").write_bytes(speech.content)
            with wave.open(io.BytesIO(speech.content), "rb") as audio:
                report["speech_response"] = {
                    "bytes": len(speech.content),
                    "seconds": audio.getnframes() / audio.getframerate(),
                    "sample_rate": audio.getframerate(),
                }
            report["spoken_answer"] = spoken_answer
            print("Voice wake, semantic route and answer audio passed", flush=True)
            post("/demo/notifications", {"enabled": False})
            assert client.get("/demo/session").json()["status"] == "available"
            accepted = post(f"/demo/orders/{order['order_id']}/accept", {"price": 210})
            post("/demo/simulation", {"advance_seconds": 7})
            waiting = app.state.demo.engine.driver_state("709")
            assert (
                waiting["status"] == "idle"
                and waiting["next_archive_bid_at"] == "2025-12-01 00:19:44"
            )
            due = pd.Timestamp(accepted["simulated_at"]) + pd.Timedelta(seconds=359)
            now = pd.Timestamp(client.get("/demo/session").json()["simulated_at"])
            post(
                "/demo/simulation",
                {"advance_seconds": int((due - now).total_seconds()) + 1},
            )
            income = client.get("/demo/income").json()
            assert income["completed_rides"] == 1 and income["gross_revenue"] == 210
            assert pd.Timestamp(income["trips"][0]["done_ts"]) == due
            session = client.get("/demo/session").json()
            assert session["active_order_id"] is None and session["zone"] == "53"
            now = pd.Timestamp(session["simulated_at"])
            post(
                "/demo/simulation",
                {
                    "advance_seconds": int(
                        (pd.Timestamp("2025-12-01 00:19:46") - now).total_seconds()
                    )
                },
            )
            resumed = app.state.demo.engine.driver_state("709")
            assert resumed["status"] == "on_trip" and resumed["order_id"] == "2110204"
            report["interception"] = {
                "accepted": accepted,
                "displaced_driver": waiting,
                "income_after_auto_completion": income,
                "original_driver_next_trip": resumed,
            }
            post("/demo/simulation", {"at": "2025-12-01 00:00:30", "running": False})
            assert client.get("/demo/income").json()["completed_rides"] == 0
            assert app.state.demo.engine.order("1695479")["status"] == "open"
            report["new_run_isolated"] = True
    report["all_source_and_model_hashes_unchanged"] = hashes == {
        str(path.relative_to(ROOT)): sha(path) for path in paths
    }
    assert report["all_source_and_model_hashes_unchanged"]
    report["all_seven_semantic_routes_correct"] = True
    (output / "api_smoke.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "result": "passed",
                "seven_functions": True,
                "voice": True,
                "interception": True,
                "auto_completion": True,
                "sources_and_models_unchanged": True,
                "report": str(output / "api_smoke.json"),
            }
        )
    )


if __name__ == "__main__":
    main()
