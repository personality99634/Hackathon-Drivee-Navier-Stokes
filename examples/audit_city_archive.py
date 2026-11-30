"""Read-only audit of source CSV and source SQLite for chronological replay."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import sqlite3

import torch

ROOT = Path(__file__).resolve().parents[1]


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def main():
    raw = ROOT / "data/raw/drivee_case_data/data"
    source = ROOT / "data/server/city-v1.sqlite3"
    db = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row

    def rows(sql, args=()):
        return [dict(row) for row in db.execute(sql, args)]

    report = {
        "database": str(source.relative_to(ROOT)),
        "connection": "mode=ro",
        "source_files": {},
    }
    for path in sorted(raw.glob("*.csv")):
        with path.open(encoding="utf-8-sig", newline="") as stream:
            header = next(csv.reader(stream))
        item = {"columns": header, "bytes": path.stat().st_size}
        if path.name in {"orders.csv", "bids.csv", "shifts.csv"}:
            item["sha256"] = digest(path)
        report["source_files"][str(path.relative_to(ROOT))] = item
    report["metadata"] = {
        r["key"]: json.loads(r["value"]) for r in rows("SELECT * FROM metadata")
    }
    report["orders"] = rows(
        """SELECT status, COUNT(*) AS count, MIN(created_ts) AS first_created,
        MAX(created_ts) AS last_created, SUM(updated_ts IS NOT NULL) AS known_cancel_time,
        SUM(final_price IS NOT NULL) AS known_final_price FROM orders GROUP BY status"""
    )
    report["bids"] = rows(
        """SELECT outcome, COUNT(*) AS count, COUNT(DISTINCT order_id) AS distinct_orders,
        MIN(bid_ts) AS first_bid, MAX(bid_ts) AS last_bid,
        SUM(accept_ts IS NOT NULL) AS known_accept, SUM(done_ts IS NOT NULL) AS known_done
        FROM bids GROUP BY outcome"""
    )
    report["timeline_coverage"] = rows(
        """WITH summary AS (
        SELECT order_id, MIN(accept_ts) AS accept_ts, MAX(done_ts) AS done_ts,
               COUNT(*) AS bids, COUNT(DISTINCT CASE WHEN accept_ts IS NOT NULL THEN driver_id END) AS accepted_drivers
        FROM bids GROUP BY order_id)
        SELECT o.status, COUNT(*) AS orders, SUM(s.order_id IS NOT NULL) AS with_any_bid,
               SUM(s.accept_ts IS NOT NULL) AS known_accept,
               SUM(s.done_ts IS NOT NULL) AS known_done,
               SUM(s.accepted_drivers > 1) AS multiple_accepted_drivers,
               SUM(s.accept_ts < o.created_ts) AS accepted_before_creation
        FROM orders o LEFT JOIN summary s USING(order_id) GROUP BY o.status"""
    )
    report["shifts"] = rows(
        """SELECT COUNT(*) AS count,COUNT(DISTINCT driver_id) AS drivers,
        MIN(shift_start) AS first_start,MAX(shift_end) AS last_end,
        SUM(shift_end < shift_start) AS negative_duration FROM shifts"""
    )[0]
    report["trips"] = rows(
        """SELECT COUNT(*) AS count,MIN(started_ts) AS first_start,
        MAX(done_ts) AS last_done,SUM(done_ts < started_ts) AS negative_duration FROM trips"""
    )[0]
    winners = rows(
        """SELECT o.order_id,o.created_ts,o.from_zone,o.to_zone,o.passenger_price,
        o.recommended_price,o.trip_distance_m,o.trip_duration_s,
        b.driver_id,b.bid_ts,b.bid_price,b.accept_ts,b.done_ts,b.shift_id
        FROM bids b JOIN orders o USING(order_id) WHERE b.accept_ts IS NOT NULL AND b.done_ts IS NOT NULL
        ORDER BY b.accept_ts LIMIT 12"""
    )
    examples = []
    for winner in winners:
        next_bid = rows(
            """SELECT order_id,driver_id,bid_ts,bid_price,accept_ts,done_ts,outcome,shift_id
            FROM bids WHERE driver_id=? AND order_id!=? AND bid_ts>? ORDER BY bid_ts LIMIT 1""",
            (winner["driver_id"], winner["order_id"], winner["accept_ts"]),
        )
        if next_bid:
            examples.append(
                {
                    "order_and_winner": winner,
                    "next_recorded_bid": next_bid[0],
                    "counterfactual_rule": "If demo driver claims before recorded accept_ts, suppress original winner's accept/done for this order; do not reassign them. Preserve their next unrelated recorded event.",
                }
            )
        if len(examples) == 3:
            break
    report["interception_examples"] = examples
    wanted_orders = {example["order_and_winner"]["order_id"] for example in examples}
    wanted_orders.update(
        example["next_recorded_bid"]["order_id"] for example in examples
    )
    report["verified_csv_examples"] = {"orders.csv": [], "bids.csv": []}
    for name in report["verified_csv_examples"]:
        found = set()
        with (raw / name).open(encoding="utf-8-sig", newline="") as stream:
            for line, row in enumerate(csv.DictReader(stream), start=2):
                if row["order_id"] not in wanted_orders:
                    continue
                report["verified_csv_examples"][name].append({"line": line, "row": row})
                found.add(row["order_id"])
                if found == wanted_orders:
                    break
    report["chronology"] = rows(
        """SELECT SUM(accept_ts < bid_ts) AS accept_before_bid,
        SUM(done_ts < accept_ts) AS done_before_accept FROM bids"""
    )[0]
    report["chronology"]["cancel_before_creation"] = rows(
        """SELECT COUNT(*) AS n
        FROM orders WHERE status='cancelled' AND updated_ts < created_ts"""
    )[0]["n"]
    report["timezone"] = (
        "CSV timestamps have no offset; the project interprets them as Asia/Yakutsk local time."
    )
    report["model_time_bounds"] = {}
    for name in ("city.pt", "pricing.pt"):
        artifact = torch.load(
            ROOT / "artifacts/city-v1" / name, weights_only=True, map_location="cpu"
        )
        report["model_time_bounds"][name] = {
            key: value
            for key, value in artifact.items()
            if key in {"available_from", "train_end", "validation_end", "archive_end"}
        }
    report["limitations"] = [
        "The CSV contains events, not continuous GPS; replay cannot assert unobserved vehicle movement or exact driver location between recorded events.",
        "Orders without a known accept/cancel time cannot be assigned an invented lifetime. Expose unknown outcome timing rather than a fabricated timeout or winner.",
        "A bid timestamp is not an acceptance timestamp. Driver may next bid while existing trip is ongoing; preserve recorded ordering without claiming inferred movement.",
        "Orders imported as completed/cancelled are terminal archive rows, not their state at an arbitrary selected time. Replay must project events into a separate demo database.",
        "Shifts rides and earnings are full-shift aggregates. Reading them before shift_end would reveal future totals.",
        "Archive model restrictions should stay intact in production. Retrospective demo inference must be explicitly labelled as using a model trained on this archive; it is not an unbiased forecast evaluation.",
    ]
    report["integrity"] = {
        "files_unchanged": all(
            digest(ROOT / path) == item["sha256"]
            for path, item in report["source_files"].items()
            if "sha256" in item
        ),
        "source_sqlite_writes": "impossible through this mode=ro connection",
    }
    db.close()
    output = ROOT / "runs/replay_demo/archive_audit.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                key: report[key]
                for key in (
                    "timeline_coverage",
                    "shifts",
                    "trips",
                    "interception_examples",
                    "model_time_bounds",
                    "integrity",
                )
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
