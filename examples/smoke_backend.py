"""Exercise the trained backend using a disposable copy of the city archive.

Run from the project root: python -m examples.smoke_backend
No live clients or simulated orders are added to the source database.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import secrets
import sqlite3
import tempfile
import time

import pandas as pd
from fastapi.testclient import TestClient

from driver_demand.backend.api import create_backend


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="data/server/city-v1.sqlite3")
    parser.add_argument("--models", default="artifacts/city-v1")
    parser.add_argument("--output", default="artifacts/city-v1/example_responses.json")
    parser.add_argument(
        "--wav", help="Also exercise the Windows voice endpoint and save a WAV"
    )
    args = parser.parse_args()
    output = Path(args.output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="backend-smoke-", dir=output.parent
    ) as folder:
        target = Path(folder) / "city.sqlite3"
        assert target.resolve().is_relative_to(output.parent)
        with closing(
            sqlite3.connect(Path(args.db).resolve().as_uri() + "?mode=ro", uri=True)
        ) as source:
            with closing(sqlite3.connect(target)) as destination:
                source.backup(destination)
        admin = secrets.token_urlsafe(32)
        app = create_backend(target, args.models, admin, worker_interval=0)
        engine = app.state.assistant
        store = app.state.store
        at = max(
            pd.Timestamp(engine.city.artifact["data_end"]),
            pd.Timestamp(engine.pricing.artifact["available_from"]),
        ).ceil("15min")
        engine.now = lambda: at
        driver = store.rows(
            "SELECT driver_id,COUNT(*) AS n FROM trips GROUP BY driver_id ORDER BY n DESC LIMIT 1"
        )[0]["driver_id"]
        zones = [zone for zone in engine.city.zones if zone != "other"]
        origin, destination = zones[:2]
        headers = {"X-Admin-Key": admin}
        results = {
            "description": "Real trained weights and archive; simulated live events on a disposable database copy",
            "as_of": str(at),
            "driver_id": driver,
            "actions": {},
            "elapsed_seconds": {},
        }
        with TestClient(app) as client:

            def checked(method, path, **kwargs):
                response = client.request(method, path, **kwargs)
                if response.status_code != 200:
                    raise RuntimeError(
                        f"{path}: {response.status_code} {response.text}"
                    )
                return response

            token = checked(
                "POST", "/admin/drivers", headers=headers, json={"driver_id": driver}
            ).json()["access_token"]
            auth = {"Authorization": "Bearer " + token}
            checked(
                "POST",
                "/me/state",
                headers=auth,
                json={
                    "event_id": "smoke-state",
                    "at": str(at),
                    "zone": origin,
                    "status": "available",
                },
            )
            checked(
                "POST",
                "/events/orders",
                headers=headers,
                json={
                    "order_id": "90000000001",
                    "created_ts": str(at),
                    "from_zone": origin,
                    "to_zone": destination,
                    "trip_distance_m": 3000,
                    "trip_duration_s": 600,
                    "passenger_price": 600,
                    "recommended_price": 600,
                    "passenger_id": "smoke-passenger",
                    "expires_ts": str(at + pd.Timedelta(minutes=20)),
                },
            )
            requests = [
                {"action": "shift_plan"},
                {"action": "waiting_zone"},
                {"action": "orders"},
                {"action": "bid", "order_id": "90000000001"},
                {
                    "action": "after_dropoff",
                    "dropoff_zone": destination,
                    "dropoff_ts": str(at + pd.Timedelta(minutes=30)),
                },
                {"action": "break"},
                {
                    "action": "daily_report",
                    "date": str((at - pd.Timedelta(days=1)).date()),
                },
            ]
            for request in requests:
                started = time.perf_counter()
                result = checked(
                    "POST",
                    "/me/assistant",
                    headers=auth,
                    json={"as_of": str(at), **request},
                ).json()
                results["elapsed_seconds"][request["action"]] = round(
                    time.perf_counter() - started, 4
                )
                results["actions"][request["action"]] = result
                assert result["speech_text"]
            results["forecast"] = checked(
                "GET",
                "/me/forecast",
                headers=auth,
                params={"as_of": str(at), "steps": 4},
            ).json()
            engine.process_notifications(at)
            results["notifications"] = checked(
                "GET", "/me/notifications", headers=auth
            ).json()["notifications"]
            assert len(results["notifications"]) == 1
            results["audio_verified"] = False
            if args.wav:
                audio = checked(
                    "POST",
                    "/me/assistant/audio",
                    headers=auth,
                    json={"action": "waiting_zone", "as_of": str(at)},
                )
                assert audio.content[:4] == b"RIFF" and audio.content[8:12] == b"WAVE"
                wav = Path(args.wav)
                wav.parent.mkdir(parents=True, exist_ok=True)
                wav.write_bytes(audio.content)
                results["audio_verified"] = True
                results["audio_bytes"] = len(audio.content)
        output.write_text(
            json.dumps(results, ensure_ascii=False, indent=2, allow_nan=False),
            encoding="utf-8",
        )
    print(
        json.dumps(
            {
                "actions": len(results["actions"]),
                "notifications": len(results["notifications"]),
                "audio_verified": results["audio_verified"],
                "output": str(output),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
