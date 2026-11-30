"""Check CSV provenance, live AI prices and order actions on an isolated demo DB."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi.testclient import TestClient
from driver_demand.backend.demo_api import create_demo_app, prepare_demo_database


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def main():
    (ROOT / ".tools").mkdir(parents=True, exist_ok=True)
    raw = ROOT / "data/raw/drivee_case_data/data/orders.csv"
    before = digest(raw)
    output = ROOT / "runs/ui_revision"
    output.mkdir(parents=True, exist_ok=True)
    evidence = {
        "source_file": str(raw.relative_to(ROOT)),
        "source_sha256": before,
        "simulation": "isolated copy; source CSV economics preserved, order IDs and replay times translated",
        "android_runtime_test": "not_run",
        "zones": [],
    }
    with tempfile.TemporaryDirectory(
        prefix="ui-revision-", dir=ROOT / ".tools"
    ) as directory:
        database = prepare_demo_database(
            ROOT / "data/server/city-v1.sqlite3", Path(directory) / "demo.sqlite3"
        )
        app = create_demo_app(
            database, ROOT / "artifacts/city-v1", "123456", worker_interval=0
        )
        with TestClient(app) as client:

            def post(path, body):
                response = client.post(path, json=body)
                response.raise_for_status()
                return response.json()

            connected = post(
                "/demo/connect", {"driver_id": "23357", "pairing_code": "123456"}
            )
            client.headers["Authorization"] = "Bearer " + connected["access_token"]
            selected = {}
            for zone in ("1", "53"):
                post("/demo/state", {"status": "available", "zone": zone})
                response = client.get("/demo/orders")
                response.raise_for_status()
                orders = response.json()["orders"]
                assert orders and all(
                    row.get("source_kind") == "csv_replay" for row in orders
                )
                comparisons = []
                for row in orders:
                    quote = post(
                        "/me/assistant", {"action": "bid", "order_id": row["order_id"]}
                    )
                    assert quote["recommended_price"] == row["ai_recommended_price"], (
                        row,
                        quote,
                    )
                    stored = app.state.store.rows(
                        "SELECT * FROM orders WHERE order_id=?", (row["order_id"],)
                    )[0]
                    selected[row["source_order_id"]] = {"card": row, "stored": stored}
                    comparisons.append(
                        {
                            "source_order_id": row["source_order_id"],
                            "source_row": row["source_row"],
                            "passenger_price": row["offered_price"],
                            "source_recommended_price": row["source_recommended_price"],
                            "ai_recommended_price": row["ai_recommended_price"],
                            "different": row["ai_recommended_price"] is not None
                            and row["offered_price"] != row["ai_recommended_price"],
                        }
                    )
                assert any(row["different"] for row in comparisons), comparisons
                evidence["zones"].append(
                    {"driver_zone": zone, "comparisons": comparisons}
                )
            verified = []
            with raw.open(encoding="utf-8-sig", newline="") as stream:
                for line, source in enumerate(csv.DictReader(stream), start=2):
                    if source["order_id"] not in selected:
                        continue
                    record = selected[source["order_id"]]
                    card = record["card"]
                    stored = record["stored"]
                    assert card["source_row"] == line, (card, line)
                    assert card["source_created_ts"] == source["created_ts"]
                    for key in ("from_zone", "to_zone"):
                        assert str(stored[key]) == source[key]
                    for key in (
                        "trip_distance_m",
                        "trip_duration_s",
                        "passenger_price",
                        "recommended_price",
                    ):
                        assert float(stored[key]) == float(source[key]), (
                            key,
                            stored[key],
                            source[key],
                        )
                    verified.append(
                        {"order_id": source["order_id"], "row": line, "source": source}
                    )
            assert len(verified) == len(selected)
            evidence["verified_csv_rows"] = verified
            candidates = post("/me/assistant", {"action": "orders"})["orders"]
            assert candidates, "No order actions to demonstrate"
            offer = candidates[0]
            quote = post(
                "/me/assistant", {"action": "bid", "order_id": offer["order_id"]}
            )
            custom = quote["recommended_price"] or offer["offered_price"]
            post("/demo/orders/" + offer["order_id"] + "/accept", {"price": custom})
            active = client.get("/demo/orders").json()["orders"][0]
            assert active["status"] == "accepted" and active["offered_price"] == custom
            completed = post("/demo/orders/" + offer["order_id"] + "/complete", {})
            assert completed
            # The archived destination may be outside the pickup limit of the
            # remaining offers. Reposition explicitly for the second action.
            post("/demo/state", {"status": "available", "zone": "1"})
            next_offer = post("/me/assistant", {"action": "orders"})["orders"][0]
            post("/demo/orders/" + next_offer["order_id"] + "/accept", {})
            accepted = client.get("/demo/orders").json()["orders"][0]
            assert accepted["offered_price"] == next_offer["offered_price"]
            evidence["actions"] = {
                "custom_price_accepted": custom,
                "passenger_price_accepted": accepted["offered_price"],
                "completion_checked": True,
                "profit_orders_use_exact_order_id": True,
            }
    assert before == digest(raw)
    evidence["source_csv_unchanged"] = True
    target = output / "csv_and_actions.json"
    target.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "verified_csv_orders": len(verified),
                "zones_checked": [r["driver_zone"] for r in evidence["zones"]],
                "actions": evidence["actions"],
                "report": str(target),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
