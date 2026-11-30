"""Independent v1.4 smoke on real archive data and an isolated demo database."""

from __future__ import annotations

import csv
import json
from pathlib import Path
import sqlite3
import sys
import tempfile

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from examples.check_city_replay import sha
from driver_demand.backend.demo_api import create_demo_app, prepare_demo_database

AT = "2025-12-15 15:30:00"
ZONE = "37"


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
    before = {str(path.relative_to(ROOT)): sha(path) for path in paths}
    report = {
        "scope": "isolated temporary copy; live server untouched",
        "at": AT,
        "zone": ZONE,
        "hashes_before": before,
        "android_runtime_visual_test": "not_run",
    }
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as archive:
        archive.row_factory = sqlite3.Row

        def source_statuses(ids):
            ids = list(set(str(value) for value in ids))
            if not ids:
                return {}
            return {
                row["order_id"]: row["status"]
                for row in archive.execute(
                    "SELECT order_id,status FROM orders WHERE order_id IN ("
                    + ",".join("?" for _ in ids)
                    + ")",
                    ids,
                )
            }

        cancelled = [
            dict(row)
            for row in archive.execute(
                """SELECT order_id,created_ts,from_zone,updated_ts FROM orders
            WHERE status='cancelled' AND from_zone=? AND created_ts<=? AND updated_ts>?
            ORDER BY created_ts DESC LIMIT 5""",
                (ZONE, AT, AT),
            )
        ]
        assert cancelled and any(row["created_ts"] == AT for row in cancelled)
        report["excluded_real_cancelled_examples"] = cancelled

        with tempfile.TemporaryDirectory(
            prefix="replay-v14-", dir=ROOT / ".tools"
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

                def cards():
                    response = client.get("/demo/orders")
                    response.raise_for_status()
                    return response.json()["orders"]

                def assert_completed_only(records, label):
                    ids = [row["order_id"] for row in records]
                    statuses = source_statuses(ids)
                    assert len(statuses) == len(set(ids)), (label, ids, statuses)
                    assert all(status == "completed" for status in statuses.values()), (
                        label,
                        statuses,
                    )
                    return statuses

                def assert_same_zone_first(records, zone):
                    local = [row for row in records if row["from_zone"] == zone]
                    remote = [row for row in records if row["from_zone"] != zone]
                    assert local and remote, (zone, records)
                    assert records[: len(local)] == local, (zone, records)
                    return {
                        "zone": zone,
                        "local_ids": [row["order_id"] for row in local],
                        "other_ids": [row["order_id"] for row in remote],
                    }

                connected = post(
                    "/demo/connect", {"driver_id": "23357", "pairing_code": "123456"}
                )
                client.headers["Authorization"] = "Bearer " + connected["access_token"]
                post("/demo/simulation", {"at": AT, "running": False, "speed": 1})
                post("/demo/state", {"status": "available", "zone": ZONE})
                first = cards()
                report["feed_source_statuses"] = assert_completed_only(first, "feed")
                report["feed_order"] = first
                report["same_zone_priority"] = [assert_same_zone_first(first, ZONE)]
                assert first[0]["order_id"] == "324600"
                assert any(
                    row["created_ts"] > first[0]["created_ts"]
                    and row["from_zone"] != ZONE
                    for row in first
                )
                post("/demo/state", {"status": "available", "zone": "15"})
                moved = cards()
                report["same_zone_priority"].append(assert_same_zone_first(moved, "15"))
                post("/demo/state", {"status": "available", "zone": ZONE})
                quotes = []
                for card in first:
                    quote = post(
                        "/me/assistant", {"action": "bid", "order_id": card["order_id"]}
                    )
                    assert quote["recommended_price"] == card["ai_recommended_price"]
                    quotes.append(
                        {
                            "order_id": card["order_id"],
                            "passenger_price": card["offered_price"],
                            "ai_price": quote["recommended_price"],
                        }
                    )
                report["quotes_match_inline"] = quotes
                offers = post("/me/assistant", {"action": "orders"})["orders"]
                report["assistant_order_source_statuses"] = assert_completed_only(
                    offers, "assistant orders"
                )
                assert offers
                post("/demo/notifications", {"enabled": True})
                app.state.assistant.process_notifications()
                notices = client.get("/me/notifications").json()["notifications"]
                assert notices
                report["notification_source_statuses"] = assert_completed_only(
                    notices, "notifications"
                )
                report["cancelled_direct_requests"] = []
                for row in cancelled:
                    bid = client.post(
                        "/me/assistant",
                        json={"action": "bid", "order_id": row["order_id"]},
                    )
                    accept = client.post(
                        f"/demo/orders/{row['order_id']}/accept", json={}
                    )
                    assert bid.status_code in {404, 409, 422}, bid.text
                    assert accept.status_code == 409, accept.text
                    report["cancelled_direct_requests"].append(
                        {
                            "order_id": row["order_id"],
                            "bid_status": bid.status_code,
                            "accept_status": accept.status_code,
                        }
                    )
                post("/demo/simulation", {"advance_seconds": 600})
                events = app.state.demo.engine.events("2025-12-15 15:29:00", limit=5000)
                assert events
                report["event_source_status_counts"] = {
                    "events": len(events),
                    "unique_orders": len(assert_completed_only(events, "events")),
                }
                report["events_for_cancelled_examples"] = [
                    event
                    for event in events
                    if event["order_id"] in {row["order_id"] for row in cancelled}
                ]
                assert not report["events_for_cancelled_examples"]
                assert_completed_only(
                    client.get("/demo/simulation").json()["events"],
                    "simulation UI events",
                )
                assert_completed_only(cards(), "feed after advance")
                assert_completed_only(
                    client.get("/me/notifications").json()["notifications"],
                    "notifications after advance",
                )
                # This second real CSV slice has an actually different neural
                # quote: passenger 120, source recommendation 200, model 140.
                # It avoids proving price submission with two equal amounts.
                post(
                    "/demo/simulation", {"at": "2025-12-01 00:20:41", "running": False}
                )
                post("/demo/state", {"status": "available", "zone": "52"})
                ai_card = next(row for row in cards() if row["order_id"] == "713536")
                ai_quote = post(
                    "/me/assistant", {"action": "bid", "order_id": ai_card["order_id"]}
                )
                assert ai_quote["recommended_price"] == ai_card["ai_recommended_price"]
                quotes = [
                    {
                        "order_id": ai_card["order_id"],
                        "passenger_price": ai_card["offered_price"],
                        "ai_price": ai_quote["recommended_price"],
                    }
                ]
                quote = next(
                    (
                        item
                        for item in quotes
                        if item["ai_price"] is not None
                        and item["ai_price"] != item["passenger_price"]
                    ),
                    None,
                )
                assert (
                    quote
                ), "The real slice must contain a differing model quote to validate actual AI price submission"
                accepted = post(
                    f"/demo/orders/{quote['order_id']}/accept",
                    {"price": quote["ai_price"]},
                )
                assert accepted["accepted_price"] == quote["ai_price"]
                claimed = app.state.demo.engine.order(quote["order_id"])
                assert (
                    claimed["assigned_driver_id"] == "23357"
                    and claimed["offered_price"] == quote["ai_price"]
                )
                saved = app.state.store.rows(
                    "SELECT price FROM demo_replay_claims WHERE run_id=? AND order_id=?",
                    (app.state.demo.run_id, quote["order_id"]),
                )[0]
                assert saved["price"] == quote["ai_price"]
                active = cards()
                assert (
                    len(active) == 1 and active[0]["offered_price"] == quote["ai_price"]
                )
                report["ai_price_accepted"] = {
                    **quote,
                    "at": "2025-12-01 00:20:41",
                    "zone": "52",
                    "source_recommended_price": ai_card["source_recommended_price"],
                    "accepted": accepted,
                    "stored_price": saved["price"],
                }
                post("/demo/simulation", {"advance_seconds": 600})
                assert_completed_only(
                    client.get("/demo/simulation").json()["events"],
                    "simulation UI events",
                )
                assert_completed_only(cards(), "feed after advance")
                assert_completed_only(
                    client.get("/me/notifications").json()["notifications"],
                    "notifications after advance",
                )
                # Main archive snapshot stays intact; the filtered scenario is a projection.
                counts = app.state.store.rows(
                    "SELECT status,COUNT(*) n FROM orders GROUP BY status"
                )
                original_counts = [
                    dict(row)
                    for row in archive.execute(
                        "SELECT status,COUNT(*) n FROM orders GROUP BY status"
                    )
                ]
                assert counts == original_counts
                report["demo_archive_order_counts_unchanged"] = True

    wanted = (
        set(report["feed_source_statuses"])
        | {row["order_id"] for row in cancelled}
        | {report["ai_price_accepted"]["order_id"]}
    )
    report["raw_csv_rows"] = []
    with (raw / "orders.csv").open(encoding="utf-8-sig", newline="") as stream:
        for line, row in enumerate(csv.DictReader(stream), start=2):
            if row["order_id"] in wanted:
                report["raw_csv_rows"].append({"line": line, "row": row})
                wanted.remove(row["order_id"])
                if not wanted:
                    break
    assert not wanted
    report["source_and_model_hashes_unchanged"] = before == {
        str(path.relative_to(ROOT)): sha(path) for path in paths
    }
    assert report["source_and_model_hashes_unchanged"]
    output = ROOT / "runs/replay_v14/api_smoke.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "result": "passed",
                "cancelled_excluded": True,
                "same_zone_first": True,
                "ai_price_accepted": report["ai_price_accepted"],
                "source_hashes_unchanged": True,
                "report": str(output.relative_to(ROOT)),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
