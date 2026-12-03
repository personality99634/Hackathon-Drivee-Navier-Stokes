from concurrent.futures import ThreadPoolExecutor
import csv
import hashlib
import json
import sqlite3

from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest
import torch

from driver_demand.backend.city_model import CityNetwork
from driver_demand.backend.demo_api import create_demo_app, prepare_demo_database
from driver_demand.backend.pricing import BidNetwork
from driver_demand.backend.storage import Store
from driver_demand.data import DataError
from driver_demand.demo_assets import default_apk_path


@pytest.fixture
def demo(tmp_path):
    source = Store(tmp_path / "source.sqlite3")
    source.set_metadata("zones", ["1", "2"])
    raw = tmp_path / "raw"
    raw.mkdir()
    columns = [
        "order_id",
        "created_ts",
        "from_zone",
        "to_zone",
        "trip_distance_m",
        "trip_duration_s",
        "passenger_price",
        "recommended_price",
        "status",
        "final_price",
        "cancel_ts",
    ]
    source_orders = []
    for index in range(8):
        poor = index == 7
        source_orders.append(
            [
                str(index + 100),
                f"2025-12-01 00:0{index}:00",
                "1" if index % 2 == 0 else "2",
                "2" if index % 2 == 0 else "1",
                12000 if poor else 1000 + 150 * index,
                1800 if poor else 300 + 25 * index,
                50 if poor else 200 + 10 * index,
                80 if poor else 280 + 10 * index,
                "done",
                50 if poor else 200 + 10 * index,
                "",
            ]
        )
    with (raw / "orders.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerows(source_orders)
    source.set_metadata("source", str(raw))
    with source.connect() as db:
        db.executemany(
            """INSERT INTO orders(order_id,created_ts,from_zone,to_zone,trip_distance_m,trip_duration_s,
                           passenger_price,recommended_price,status,final_price,historical) VALUES(?,?,?,?,?,?,?,?,'completed',?,1)""",
            [tuple(row[:8]) + (row[9],) for row in source_orders],
        )
    source.add_coverage("2025-12-15 00:00:00", "2025-12-22 00:00:00")
    with source.connect() as db:
        db.executemany(
            "INSERT INTO distances VALUES(?,?,?)",
            [("1", "1", 0), ("2", "2", 0), ("1", "2", 1), ("2", "1", 1)],
        )
    models = tmp_path / "models"
    models.mkdir()
    model = CityNetwork(2)
    with torch.no_grad():
        for value in model.parameters():
            value.zero_()
        model.layers[-1].bias.fill_(np.log(10))
    economics = {
        zone: {
            "fare": 400.0,
            "distance_km": 2.0,
            "trip_minutes": 10.0,
            "competition_by_hour": [2.0] * 24,
        }
        for zone in ["1", "2"]
    }
    torch.save(
        {
            "version": 1,
            "state_dict": model.state_dict(),
            "zones": ["1", "2"],
            "baseline": torch.ones(2, 7, 24),
            "train_end": "2025-12-18 00:00:00",
            "validation_end": "2025-12-20 00:00:00",
            "data_end": "2025-12-22 00:00:00",
            "economics": economics,
        },
        models / "city.pt",
    )
    model = BidNetwork(2)
    with torch.no_grad():
        for value in model.parameters():
            value.zero_()
    torch.save(
        {
            "version": 1,
            "state_dict": model.state_dict(),
            "zones": ["1", "2"],
            "mean": torch.zeros(13),
            "std": torch.ones(13),
            "temperature": 1.0,
            "base_acceptance": 0.5,
            "completion_given_acceptance": 0.9,
            "ratio_limits": [0.5, 1.5],
            "available_from": "2025-12-22 00:00:00",
            "passenger_history_trained": False,
        },
        models / "pricing.pt",
    )
    database = prepare_demo_database(source.path, tmp_path / "demo.sqlite3")
    app = create_demo_app(database, models, "123456", worker_interval=0)
    return source, database, models, app, TestClient(app)


def connect(client, driver="23357"):
    response = client.post(
        "/demo/connect", json={"driver_id": driver, "pairing_code": "123456"}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": "Bearer " + response.json()["access_token"]}


@pytest.mark.parametrize("local_build", [False, True])
def test_apk_download_uses_bundle_and_prefers_local_build(demo, tmp_path, local_build):
    _, database, models, _, _ = demo
    bundled = tmp_path / "downloads/driver-ai-demo.apk"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"bundled-apk-content")
    expected = bundled.read_bytes()
    if local_build:
        built = tmp_path / "android/app/build/outputs/apk/debug/app-debug.apk"
        built.parent.mkdir(parents=True)
        built.write_bytes(b"newer-local-apk-content")
        expected = built.read_bytes()
    app = create_demo_app(
        database,
        models,
        "123456",
        worker_interval=0,
        apk_path=default_apk_path(tmp_path),
    )
    response = TestClient(app).get("/demo/app.apk")
    assert response.status_code == 200
    assert response.content == expected
    assert response.headers["content-type"] == "application/vnd.android.package-archive"


def test_snapshot_never_mutates_or_overwrites_archive(demo):
    source, database, models, app, client = demo
    connect(client)
    assert source.rows("SELECT COUNT(*) AS n FROM orders")[0]["n"] == 8
    assert not source.metadata("demo_simulator", False)
    assert prepare_demo_database(source.path, database) == database
    with pytest.raises(DataError):
        prepare_demo_database(source.path, source.path)
    with pytest.raises(DataError):
        create_demo_app(source.path, models, "123456")
    other = Store(database.parent / "unmarked.sqlite3")
    with pytest.raises(DataError):
        prepare_demo_database(source.path, other.path)


def test_pairing_auth_session_and_persistence(demo):
    _, database, models, app, client = demo
    assert client.get("/demo/session").status_code == 401
    assert (
        client.post(
            "/demo/connect", json={"driver_id": "23357", "pairing_code": "wrong"}
        ).status_code
        == 401
    )
    headers = connect(client)
    session = client.get("/demo/session", headers=headers).json()
    assert session["driver_id"] == "23357" and session["zone"] == "1"
    assert session["shift_active_minutes"] == 50
    assert session["simulation"] is True and session["income_basis"] == "gross_revenue"
    before = client.get("/demo/income", headers=headers).json()
    assert before["completed_rides"] == 3 and len(before["trips"]) == 3
    again = connect(client)
    assert client.get("/demo/income", headers=again).json()["completed_rides"] == 3
    restored = TestClient(
        create_demo_app(database, models, "123456", worker_interval=0)
    )
    assert (
        restored.get("/demo/session", headers=headers).json()["simulated_at"]
        == client.get("/demo/session", headers=headers).json()["simulated_at"]
    )
    assert restored.get("/me/profile", headers=headers).status_code == 200


def test_accept_complete_income_assignment_and_after_dropoff(demo):
    _, _, _, app, client = demo
    headers = connect(client)
    other = connect(client, "23358")
    before = client.get("/demo/income", headers=headers).json()
    orders = client.get("/demo/orders", headers=headers).json()["orders"]
    assert (
        len(orders) == 8
        and any(o["profitable"] for o in orders)
        and any(not o["profitable"] for o in orders)
    )
    order = orders[0]
    key = order["order_id"]
    expected_minutes = order["pickup_minutes"] + order["trip_minutes"]
    assert (
        abs(
            (
                pd.Timestamp(order["estimated_dropoff_ts"]) - app.state.demo.now()
            ).total_seconds()
            / 60
            - expected_minutes
        )
        < 0.01
    )
    accepted = client.post(
        f"/demo/orders/{key}/accept", headers=headers, json={"price": 500}
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["simulated_acceptance"] is True
    assert (
        client.post(f"/demo/orders/{key}/accept", headers=other, json={}).status_code
        == 409
    )
    assert (
        client.post(f"/demo/orders/{key}/complete", headers=other, json={}).status_code
        == 409
    )
    assert (
        client.post(
            "/demo/state", headers=headers, json={"status": "offline"}
        ).status_code
        == 409
    )
    active = client.get("/demo/orders", headers=headers).json()["orders"]
    assert (
        len(active) == 8
        and active[0]["status"] == "accepted"
        and active[0]["offered_price"] == 500
    )
    assert all(row["status"] == "open" for row in active[1:])
    assert pd.Timestamp(active[0]["estimated_dropoff_ts"]) == pd.Timestamp(
        accepted.json()["simulated_at"]
    ) + pd.Timedelta(minutes=expected_minutes)
    assert client.get("/demo/session", headers=headers).json()["active_order_id"] == key
    complete = client.post(f"/demo/orders/{key}/complete", headers=headers, json={})
    assert complete.status_code == 200, complete.text
    assert complete.json()["recommendation"]["action"] == "after_dropoff"
    session = client.get("/demo/session", headers=headers).json()
    assert (
        session["zone"] == order["to_zone"]
        and session["status"] == "available"
        and session["active_order_id"] is None
    )
    income = client.get("/demo/income", headers=headers).json()
    assert income["completed_rides"] == before["completed_rides"] + 1
    assert income["gross_revenue"] == before["gross_revenue"] + 500
    assert income["report"]["actual_causal_uplift"] is None
    assert (
        client.post(
            f"/demo/orders/{key}/complete", headers=headers, json={}
        ).status_code
        == 409
    )


def test_legacy_feed_shows_every_open_order_by_pickup_distance(demo, monkeypatch):
    _, _, _, app, client = demo
    headers = connect(client)
    runtime = app.state.demo
    at = runtime.now()
    with runtime.store.connect() as db:
        template = dict(
            db.execute("SELECT * FROM orders WHERE status='open' LIMIT 1").fetchone()
        )
        display = db.execute(
            "SELECT payload FROM demo_order_display WHERE order_id=?",
            (template["order_id"],),
        ).fetchone()[0]
        columns = list(template)
        rows = []
        for index in range(60):
            row = dict(
                template,
                order_id=f"feed-{index:03d}",
                from_zone="2",
                created_ts=str(at),
            )
            rows.append(tuple(row[column] for column in columns))
        db.executemany(
            f"INSERT INTO orders ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
            rows,
        )
        db.executemany(
            "INSERT INTO demo_order_display VALUES(?,?)",
            [(f"feed-{index:03d}", display) for index in range(60)],
        )
    calls = []

    def distance(origin, destination, profile):
        calls.append((origin, destination))
        return (0, 0) if destination == origin else (100, 120)

    monkeypatch.setattr(runtime.assistant, "distance", distance)
    response = client.get("/demo/orders", headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()
    assert len(result["orders"]) == result["available_count"] == 68
    assert result["sort"] == "pickup_distance_asc"
    assert [row["pickup_km"] for row in result["orders"]] == sorted(
        row["pickup_km"] for row in result["orders"]
    )
    assert sorted(calls) == [("1", "1"), ("1", "2")]
    assert all(
        not row["profitable"]
        for row in result["orders"]
        if row["from_zone"] == "2"
    )


def test_legacy_unknown_routes_remain_visible_without_prices_and_cannot_be_accepted(
    demo, monkeypatch
):
    _, _, _, app, client = demo
    headers = connect(client)
    runtime = app.state.demo
    monkeypatch.setattr(
        runtime.assistant,
        "distance",
        lambda origin, zone, profile: (0, 0) if origin == zone else (float("nan"), 2),
    )
    response = client.get("/demo/orders", headers=headers)
    assert response.status_code == 200, response.text
    feed = response.json()["orders"]
    assert len(feed) == 8
    unknown = [row for row in feed if row["from_zone"] == "2"]
    assert len(unknown) == 4
    assert feed[-4:] == unknown
    assert all(
        row["pickup_km"] is None
        and row["pickup_minutes"] is None
        and row["ai_recommended_price"] is None
        and row["ai_price_status"] == "unknown_pickup_distance"
        and not row["profitable"]
        for row in unknown
    )
    response = client.post(
        f"/demo/orders/{unknown[0]['order_id']}/accept", headers=headers, json={}
    )
    assert response.status_code in (400, 422)


def test_expired_order_cannot_be_accepted_and_new_batch_appears(demo):
    _, _, _, app, client = demo
    headers = connect(client)
    keys = {
        row["order_id"]
        for row in client.get("/demo/orders", headers=headers).json()["orders"]
    }
    with app.state.demo.lock:
        app.state.demo.advance(app.state.demo.now() + pd.Timedelta(minutes=31))
    assert (
        client.post(
            f"/demo/orders/{next(iter(keys))}/accept", headers=headers, json={}
        ).status_code
        == 409
    )
    fresh = client.get("/demo/orders", headers=headers).json()["orders"]
    assert len(fresh) == 8 and keys.isdisjoint(row["order_id"] for row in fresh)


def test_same_order_concurrent_claim_has_single_owner(demo):
    _, _, _, app, client = demo
    a = connect(client)
    b = connect(client, "23358")
    key = client.get("/demo/orders", headers=a).json()["orders"][0]["order_id"]

    def claim(headers):
        return client.post(
            f"/demo/orders/{key}/accept", headers=headers, json={}
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, [a, b]))
    assert sorted(results) == [200, 409]
    assert (
        len(
            app.state.store.rows(
                "SELECT * FROM order_assignments WHERE order_id=?", (key,)
            )
        )
        == 1
    )


def test_scenarios_drive_real_assistant_and_do_not_claim_city_coverage(demo):
    _, _, _, app, client = demo
    headers = connect(client)
    initial = app.state.demo.now()
    for request in (
        {"text": "Где выгодный район поблизости?"},
        {"action": "shift_plan"},
        {"action": "orders"},
        {"action": "daily_report"},
    ):
        response = client.post("/me/assistant", headers=headers, json=request)
        assert response.status_code == 200, response.text
        assert response.json()["speech_text"]
    key = client.get("/demo/orders", headers=headers).json()["orders"][0]["order_id"]
    quote = client.post(
        "/me/assistant", headers=headers, json={"action": "bid", "order_id": key}
    )
    assert quote.status_code == 200, quote.text
    assert quote.json()["order_id"] == key
    response = client.post(
        "/demo/scenario", headers=headers, json={"scenario": "long_shift"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["shift_active_minutes"] == 250
    rest = client.post(
        "/me/assistant", headers=headers, json={"action": "break"}
    ).json()
    assert rest["decision"] == "take_break"
    assert app.state.demo.now() > initial
    assert not app.state.store.rows(
        "SELECT * FROM coverage WHERE source='live' AND start_ts>='2025-12-22 00:00:00'"
    )
    normal = client.post("/demo/scenario", headers=headers, json={"scenario": "normal"})
    assert normal.status_code == 200 and normal.json()["shift_active_minutes"] == 0
    day = client.post("/demo/scenario", headers=headers, json={"scenario": "daytime"})
    assert pd.Timestamp(day.json()["simulated_at"]).hour == 14
    dropoff = client.post(
        "/demo/scenario", headers=headers, json={"scenario": "after_dropoff"}
    ).json()
    assert dropoff["zone"] == "2" and dropoff["last_dropoff_zone"] == "2"


def test_notifications_state_and_apk_failure_are_explicit(demo):
    _, _, _, app, client = demo
    headers = connect(client)
    assert (
        client.post(
            "/demo/state",
            headers=headers,
            json={"status": "available", "zone": "99999"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/demo/state", headers=headers, json={"status": "offline"}
        ).status_code
        == 200
    )
    key = client.get("/demo/orders", headers=headers).json()["orders"][0]["order_id"]
    assert (
        client.post(f"/demo/orders/{key}/accept", headers=headers, json={}).status_code
        == 409
    )
    assert (
        client.post(
            "/demo/state", headers=headers, json={"status": "available"}
        ).status_code
        == 200
    )
    app.state.assistant.process_notifications()
    notifications = client.get("/me/notifications", headers=headers)
    assert notifications.status_code == 200 and notifications.json()["notifications"]
    assert client.get("/demo/app.apk").status_code == 404
    assert client.get("/").status_code == 200


def test_replay_preserves_csv_economics_and_model_quote_is_not_csv_recommendation(demo):
    source, _, _, app, client = demo
    path = source.path.parent / "raw/orders.csv"
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    with path.open(encoding="utf-8", newline="") as stream:
        raw = {
            row["order_id"]: (line, row)
            for line, row in enumerate(csv.DictReader(stream), 2)
        }
    headers = connect(client)
    cards = client.get("/demo/orders", headers=headers).json()["orders"]
    differences = []
    for card in cards:
        line, original = raw[card["source_order_id"]]
        stored = app.state.store.rows(
            "SELECT * FROM orders WHERE order_id=?", (card["order_id"],)
        )[0]
        assert card["order_id"] != original["order_id"]
        assert card["source_kind"] == "csv_replay"
        assert card["source_row"] == line and card["source_file"] == "orders.csv"
        assert card["source_created_ts"] == original["created_ts"]
        assert card["provenance"]["source_order_id"] == original["order_id"]
        assert stored["passenger_id"] is None
        for field in [
            "passenger_price",
            "recommended_price",
            "trip_distance_m",
            "trip_duration_s",
        ]:
            assert stored[field] == float(original[field])
        for field in ["from_zone", "to_zone"]:
            assert stored[field] == original[field]
        quote = client.post(
            "/me/assistant",
            headers=headers,
            json={"action": "bid", "order_id": card["order_id"]},
        ).json()
        assert quote["recommended_price"] == card["ai_recommended_price"]
        if card["ai_recommended_price"] is not None:
            differences.append(card["ai_recommended_price"] != card["offered_price"])
            assert card["ai_price_delta"] == round(
                card["ai_recommended_price"] - card["offered_price"], 2
            )
    assert sum(differences) >= 4
    assert any(
        card["ai_recommended_price"] not in (None, card["source_recommended_price"])
        for card in cards
    )
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert (
        source.rows("SELECT COUNT(*) AS n FROM orders WHERE historical=0")[0]["n"] == 0
    )


def test_template_migration_preserves_active_trip_income_and_clock(demo):
    _, database, models, app, client = demo
    headers = connect(client)
    cards = client.get("/demo/orders", headers=headers).json()["orders"]
    active = cards[0]["order_id"]
    stale = cards[1]["order_id"]
    assert (
        client.post(
            f"/demo/orders/{active}/accept", headers=headers, json={"price": 333}
        ).status_code
        == 200
    )
    with app.state.store.connect() as db:
        for key in (active, stale):
            payload = json.loads(
                db.execute(
                    "SELECT payload FROM demo_order_display WHERE order_id=?", (key,)
                ).fetchone()[0]
            )
            payload.pop("source_kind")
            db.execute(
                "UPDATE demo_order_display SET payload=? WHERE order_id=?",
                (json.dumps(payload), key),
            )
    clock = app.state.demo.now()
    income = client.get("/demo/income", headers=headers).json()
    restored = create_demo_app(database, models, "123456", worker_interval=0)
    restored_client = TestClient(restored)
    assert restored.state.demo.now() == clock
    assert restored.state.demo.active_order("23357")["order_id"] == active
    assert (
        restored.state.store.rows(
            "SELECT status FROM orders WHERE order_id=?", (stale,)
        )[0]["status"]
        == "cancelled"
    )
    assert restored_client.get("/demo/income", headers=headers).json() == income
    assert (
        restored_client.post(
            f"/demo/orders/{active}/complete", headers=headers, json={}
        ).status_code
        == 200
    )
