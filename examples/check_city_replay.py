"""Verify chronological replay against real CSV events on a temporary DB copy."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from driver_demand.backend.city_replay import CityReplay
from driver_demand.backend.demo_api import prepare_demo_database


def sha(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def main():
    (ROOT / ".tools").mkdir(parents=True, exist_ok=True)
    source = ROOT / "data/server/city-v1.sqlite3"
    raw = ROOT / "data/raw/drivee_case_data/data"
    paths = [source, *(raw / name for name in ("orders.csv", "bids.csv", "shifts.csv"))]
    hashes = {str(path.relative_to(ROOT)): sha(path) for path in paths}
    report = {
        "test_database": "temporary isolated copy",
        "source_hashes_before": hashes,
    }
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        cancellation = dict(
            db.execute(
                """SELECT order_id,created_ts,updated_ts FROM orders
            WHERE status='cancelled' AND updated_ts IS NOT NULL ORDER BY updated_ts LIMIT 1"""
            ).fetchone()
        )
    with tempfile.TemporaryDirectory(
        prefix="city-replay-smoke-", dir=ROOT / ".tools"
    ) as directory:
        database = prepare_demo_database(source, Path(directory) / "demo.sqlite3")
        started = time.perf_counter()
        engine = CityReplay(database)
        report["index_seconds"] = round(time.perf_counter() - started, 3)
        report["bounds"] = engine.bounds()
        engine.seek("2025-12-01 00:00:30")
        order = engine.order("1695479")
        assert order["status"] == "open" and order["passenger_price"] == 210
        assert order["from_zone"] == "37" and order["to_zone"] == "53"
        engine.advance("2025-12-01 00:00:37")
        accepted = engine.order("1695479")
        assert (
            accepted["status"] == "accepted" and accepted["assigned_driver_id"] == "709"
        )
        engine.advance("2025-12-01 00:11:25")
        completed = engine.order("1695479")
        assert (
            completed["status"] == "completed"
            and completed["assigned_driver_id"] == "709"
        )
        report["unmodified_trip"] = {
            key: completed.get(key)
            for key in (
                "source_order_id",
                "created_ts",
                "from_zone",
                "to_zone",
                "passenger_price",
                "archive_driver_id",
                "archive_accept_ts",
                "archive_done_ts",
                "status",
            )
        }
        engine.seek("2025-12-01 00:00:30")
        claimed = engine.claim("1695479", "23357", 210)
        engine.advance("2025-12-01 00:00:37")
        waiting = engine.driver_state("709")
        assert (
            waiting["status"] == "idle"
            and waiting["next_archive_bid_at"] == "2025-12-01 00:19:44"
        )
        engine.advance("2025-12-01 00:19:43")
        assert engine.driver_state("709")["status"] == "idle"
        assert engine.order("1695479")["assigned_driver_id"] == "23357"
        events = engine.events("2025-12-01 00:00:00", limit=5000)
        suppressed = [
            event
            for event in events
            if event["order_id"] == "1695479"
            and event["kind"] in {"order_accepted", "order_completed"}
        ]
        assert not suppressed
        engine.advance("2025-12-01 00:19:44")
        resumed_bid = engine.driver_state("709")
        assert resumed_bid["status"] == "available"
        engine.advance("2025-12-01 00:19:46")
        resumed_trip = engine.driver_state("709")
        assert (
            resumed_trip["status"] == "on_trip"
            and resumed_trip["order_id"] == "2110204"
        )
        report["interception"] = {
            "claim": claimed,
            "original_driver_waiting": waiting,
            "original_driver_at_next_bid": resumed_bid,
            "original_driver_at_next_accept": resumed_trip,
            "original_accept_and_completion_suppressed": True,
        }
        unknown = engine.order("740416")
        assert unknown["status"] == "unknown" and unknown["expires_ts"] is None
        assert all(row["order_id"] != "740416" for row in engine.orders(limit=10000))
        report["missing_lifecycle"] = {
            key: unknown.get(key)
            for key in (
                "order_id",
                "archive_status",
                "status",
                "expires_ts",
                "assigned_driver_id",
            )
        }
        engine.seek(cancellation["created_ts"])
        assert engine.order(cancellation["order_id"])["status"] == "open"
        engine.advance(cancellation["updated_ts"])
        assert engine.order(cancellation["order_id"])["status"] == "cancelled"
        report["exact_cancellation"] = cancellation
    after = {str(path.relative_to(ROOT)): sha(path) for path in paths}
    assert after == hashes
    report["source_unchanged"] = True
    output = ROOT / "runs/replay_demo/city_engine_smoke.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "result": "passed",
                "index_seconds": report["index_seconds"],
                "source_unchanged": True,
                "report": str(output.relative_to(ROOT)),
            }
        )
    )


if __name__ == "__main__":
    main()
