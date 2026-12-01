"""Smart offers against the real CSV archive, using a disposable database.

Run after scripts/Setup.ps1. No live server is needed or contacted. The expiry
check waits for the actual twenty-second wall-clock deadline.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from math import isclose
from pathlib import Path
import sqlite3
import sys
import tempfile
import time

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from driver_demand.backend.demo_api import create_demo_app, prepare_demo_database

START = "2025-12-01 03:54:00"
OFFER_AT = "2025-12-01 04:07:00"
CURRENT = "323275"
FOLLOWING = "764012"
ZONE = "5"
DROPOFF = "27"
FALLBACK = "6650"
FALLBACK_START = "2025-12-01 02:04:00"
FALLBACK_ZONE = "37"


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def main():
    source = ROOT / "data/server/city-v1.sqlite3"
    raw = ROOT / "data/raw/drivee_case_data/data"
    models = ROOT / "artifacts/city-v1"
    checked = [
        source,
        *(raw / name for name in ("orders.csv", "bids.csv", "zone_distances.csv")),
        *(models / name for name in ("city.pt", "pricing.pt")),
    ]
    before = {str(path.relative_to(ROOT)): digest(path) for path in checked}
    report = {
        "scope": "disposable database; original archive and live server untouched",
        "start": START,
        "offer_at": OFFER_AT,
        "zone": ZONE,
        "current_order_id": CURRENT,
        "following_order_id": FOLLOWING,
        "hashes_before": before,
        "phone_microphone_and_visual_test": "not_run",
    }
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        report["archive_rows"] = [
            dict(row)
            for row in db.execute(
                """SELECT o.order_id,o.created_ts,o.from_zone,o.to_zone,
                o.passenger_price,o.trip_distance_m,o.trip_duration_s,
                b.driver_id,b.accept_ts,b.done_ts
                FROM orders o JOIN bids b USING(order_id)
                WHERE o.order_id IN (?,?,?) AND b.accept_ts IS NOT NULL""",
                (CURRENT, FOLLOWING, FALLBACK),
            )
        ]
    assert len(report["archive_rows"]) == 3
    (ROOT / ".tools").mkdir(exist_ok=True)
    print("Preparing an isolated archive replay...", flush=True)
    with tempfile.TemporaryDirectory(prefix="smart-offer-", dir=ROOT / ".tools") as tmp:
        database = prepare_demo_database(source, Path(tmp) / "demo.sqlite3")
        app = create_demo_app(
            database, models, "123456", worker_interval=0, replay=True
        )
        with TestClient(app) as client:

            def post(path, body, *, token=None):
                headers = {"Authorization": "Bearer " + token} if token else None
                response = client.post(path, json=body, headers=headers)
                response.raise_for_status()
                return response.json()

            def get(path):
                response = client.get(path)
                response.raise_for_status()
                return response.json()

            tokens = {}
            for driver in ("23357", "23358"):
                tokens[driver] = post(
                    "/demo/connect", {"driver_id": driver, "pairing_code": "123456"}
                )["access_token"]
            client.headers["Authorization"] = "Bearer " + tokens["23357"]

            def begin(order_id=CURRENT, at=START, zone=ZONE):
                post("/demo/simulation", {"at": at, "running": False, "speed": 1})
                post("/demo/state", {"status": "available", "zone": zone})
                post("/demo/notifications", {"enabled": True})
                cards = get("/demo/orders")["orders"]
                assert any(card["order_id"] == order_id for card in cards)
                post(f"/demo/orders/{order_id}/accept", {})

            def prime():
                begin()
                post("/demo/simulation", {"advance_seconds": 600})
                assert get("/demo/smart-offer")["offer"] is None  # 354 s remain
                post("/demo/notifications", {"enabled": False})
                post("/demo/simulation", {"advance_seconds": 180})
                assert get("/demo/smart-offer")["offer"] is None
                post("/demo/notifications", {"enabled": True})
                offer = get("/demo/smart-offer")["offer"]
                assert offer is not None, "Expected a profitable real archive candidate"
                assert offer["current_order_id"] == CURRENT
                assert offer["order"]["order_id"] == FOLLOWING, offer
                assert offer["order"]["from_zone"] == DROPOFF
                assert offer["order"]["profitable"]
                assert offer["remaining_seconds"] == 174
                assert 0 < offer["ttl_seconds"] <= 20
                assert offer["pickup_estimate_source"] == "bids.csv"
                assert offer["pickup_estimate_count"] == 33
                assert offer["order"]["offered_price"] == 260
                assert offer["order"]["estimated_dropoff_ts"] == "2025-12-01 04:20:26"
                return offer

            # The shortcut seeks the first eligible instant rather than a
            # fixed 1/5-minute increment or the original NPC's completion time.
            begin()
            shortcut = post(f"/demo/orders/{CURRENT}/skip", {})
            assert shortcut["outcome"] == "smart_offer", shortcut
            shortcut_offer = shortcut["smart_offer"]
            assert shortcut_offer["order"]["order_id"] == FOLLOWING
            assert shortcut_offer["remaining_seconds"] == 180
            assert get("/demo/session")["simulated_at"] == "2025-12-01 04:06:54"
            assert get("/demo/session")["active_order_id"] == CURRENT
            assert get("/demo/income")["completed_rides"] == 0
            assert get("/demo/smart-offer")["offer"]["id"] == shortcut_offer["id"]
            report["skip_to_first_smart_offer"] = shortcut

            # A second real order has no open candidate in district 24 during
            # its near-dropoff window. The origin differs from its pickup
            # district, proving that the shortcut includes nonzero approach
            # time and uses our acceptance time, not the archive driver's.
            begin(FALLBACK, FALLBACK_START, FALLBACK_ZONE)
            claim = app.state.demo.engine.order(FALLBACK)
            assert isclose(claim["replay_pickup_km"], 2.158)
            assert isclose(claim["replay_pickup_seconds"], 310.752)
            assert claim["trip_duration_s"] == 744
            expected_due = datetime.fromisoformat(FALLBACK_START) + timedelta(
                seconds=310.752 + 744
            )
            fallback = post(f"/demo/orders/{FALLBACK}/skip", {})
            assert fallback["outcome"] == "completed", fallback
            assert fallback["status"] == "completed"
            assert fallback["order_id"] == FALLBACK
            assert fallback["smart_offer"] is None
            session = get("/demo/session")
            actual_due = datetime.fromisoformat(session["simulated_at"])
            assert abs((actual_due - expected_due).total_seconds()) <= 0.000001
            archived = next(
                r for r in report["archive_rows"] if r["order_id"] == FALLBACK
            )
            assert session["simulated_at"] != archived["done_ts"]
            assert session["active_order_id"] is None
            assert session["zone"] == "24"
            income = get("/demo/income")
            assert income["completed_rides"] == 1
            assert income["gross_revenue"] == 480
            assert get("/demo/smart-offer")["offer"] is None
            report["skip_without_candidate_completes"] = {
                "result": fallback,
                "started_at": FALLBACK_START,
                "expected_due": str(expected_due),
                "actual_due": session["simulated_at"],
                "archive_done_ts": archived["done_ts"],
                "pickup_seconds": claim["replay_pickup_seconds"],
                "trip_seconds": claim["trip_duration_s"],
                "income": income,
            }

            offer = prime()
            report["offer"] = offer
            again = get("/demo/smart-offer")["offer"]
            assert again["id"] == offer["id"]
            assert again["ttl_seconds"] <= offer["ttl_seconds"]
            response_path = f"/demo/smart-offer/{offer['id']}/respond"
            unclear = client.post(response_path, json={"text": "расскажи про погоду"})
            assert unclear.status_code == 422, unclear.text
            assert get("/demo/smart-offer")["offer"]["id"] == offer["id"]
            skipped = post(response_path, {"text": "пропускай"})
            assert skipped["status"] == "skipped"
            assert get("/demo/smart-offer")["offer"] is None
            assert app.state.demo.engine.order(FOLLOWING)["status"] == "open"
            assert client.post(response_path, json={"text": "бери"}).status_code == 409
            report["skip_and_dedup"] = True

            offer = prime()
            post("/demo/notifications", {"enabled": False})
            assert get("/demo/smart-offer")["offer"] is None
            assert (
                client.post(
                    f"/demo/smart-offer/{offer['id']}/respond", json={"text": "бери"}
                ).status_code
                == 409
            )
            report["notification_switch_cancels_offer"] = True

            offer = prime()
            post(
                "/demo/state",
                {"status": "available", "zone": DROPOFF},
                token=tokens["23358"],
            )
            post(f"/demo/orders/{FOLLOWING}/accept", {}, token=tokens["23358"])
            assert (
                client.post(
                    f"/demo/smart-offer/{offer['id']}/respond", json={"text": "бери"}
                ).status_code
                == 409
            )
            assert (
                app.state.demo.engine.order(FOLLOWING)["assigned_driver_id"] == "23358"
            )
            report["competing_driver_wins_before_response"] = True

            report["queued_actions"] = []
            for text, price in (("ставь двести", 200), ("бери", 260)):
                offer = prime()
                response = post(
                    f"/demo/smart-offer/{offer['id']}/respond", {"text": text}
                )
                assert response["status"] == "queued"
                assert response["accepted_price"] == price
                session = get("/demo/session")
                assert session["active_order_id"] == CURRENT
                assert session["queued_order_id"] == FOLLOWING
                assert get("/demo/income")["completed_rides"] == 0
                poll = get("/demo/smart-offer")
                assert poll["offer"] is None
                assert poll["queued_order"]["order_id"] == FOLLOWING
                assert poll["queued_order"]["estimated_dropoff_ts"] is None
                post(
                    "/demo/state",
                    {"status": "available", "zone": DROPOFF},
                    token=tokens["23358"],
                )
                competitor = client.post(
                    f"/demo/orders/{FOLLOWING}/accept",
                    json={},
                    headers={"Authorization": "Bearer " + tokens["23358"]},
                )
                assert competitor.status_code == 409
                post("/demo/simulation", {"advance_seconds": 174})
                session = get("/demo/session")
                assert session["active_order_id"] == FOLLOWING
                assert session["queued_order_id"] is None
                assert get("/demo/income")["completed_rides"] == 1
                # Move past the NPC acceptance at 04:10:50. The reserved trip
                # remains assigned to the client; the NPC does not steal it.
                post("/demo/simulation", {"advance_seconds": 60})
                claimed = app.state.demo.engine.order(FOLLOWING)
                assert claimed["assigned_driver_id"] == "23357"
                assert claimed["status"] == "accepted"
                assert claimed["claimed_ts"] == "2025-12-01 04:09:54"
                assert claimed["replay_pickup_seconds"] == 190
                completed = post(f"/demo/orders/{FOLLOWING}/complete", {})
                assert completed["simulated_at"] == "2025-12-01 04:20:26"
                income = get("/demo/income")
                assert income["completed_rides"] == 2
                assert income["gross_revenue"] == 500 + price
                assert {r["order_id"] for r in income["trips"]} == {CURRENT, FOLLOWING}
                report["queued_actions"].append(
                    {"text": text, "accepted_price": price, "income": income}
                )

            offer = prime()
            print(
                "Checking the real 20-second deadline with simulation paused...",
                flush=True,
            )
            started = time.monotonic()
            time.sleep(offer["ttl_seconds"] + 0.05)
            assert get("/demo/session")["simulated_at"] == OFFER_AT
            assert get("/demo/smart-offer")["offer"] is None
            assert (
                client.post(
                    f"/demo/smart-offer/{offer['id']}/respond", json={"text": "бери"}
                ).status_code
                == 409
            )
            assert app.state.demo.engine.order(FOLLOWING)["status"] == "open"
            report["timeout_wall_seconds"] = round(time.monotonic() - started, 3)

    after = {str(path.relative_to(ROOT)): digest(path) for path in checked}
    assert (
        before == after
    ), "The source archive or model files changed during this check"
    report["source_and_model_hashes_unchanged"] = True
    report["result"] = "passed"
    output = ROOT / "runs/smart-offer/api-smoke.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps({"result": "passed", "report": str(output.relative_to(ROOT))}))


if __name__ == "__main__":
    main()
