"""Independent integration checks for a city replay and driver overrides.

The tiny archive is deliberately deterministic: a competing driver owns two
recorded trips, one order is cancelled and one has no recorded closing time.
No test changes the real CSV archive or the real demo driver's active shift.
"""

from __future__ import annotations

import csv
import hashlib
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest
import torch

from driver_demand.backend.city_model import CityNetwork
from driver_demand.backend.city_replay import CityReplay
from driver_demand.backend.demo_api import create_demo_app, prepare_demo_database
from driver_demand.backend.pricing import BidNetwork
from driver_demand.backend.storage import Store


DAY = "2025-12-10 "


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_csv(path, columns, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerows(rows)


@pytest.fixture
def replay(tmp_path, request):
    source = Store(tmp_path / "source.sqlite3")
    raw = tmp_path / "raw"
    raw.mkdir()
    source.set_metadata("source", str(raw))
    source.set_metadata("zones", ["1", "2"])
    source.set_metadata("archive_end", "2025-12-22 00:00:00")
    source.set_metadata("import_status", "complete")
    source.add_coverage("2025-12-01 00:00:00", "2025-12-22 00:00:00")
    order_rows = [
        ("100", DAY + "12:00:00", "1", "2", 2000, 300, 300, 400, "done", 400, ""),
        ("101", DAY + "12:05:00", "2", "1", 3000, 500, 500, 600, "done", 600, ""),
        (
            "102",
            DAY + "12:01:00",
            "1",
            "2",
            1000,
            200,
            250,
            300,
            "cancel",
            "",
            DAY + "12:08:00",
        ),
        ("103", DAY + "12:00:40", "1", "2", 1200, 200, 260, 300, "done", 300, ""),
        ("104", DAY + "12:40:00", "1", "2", 1000, 200, 350, 400, "done", 400, ""),
    ]
    bid_rows = [
        (
            "100",
            "7",
            "70",
            DAY + "12:01:00",
            "feed",
            400,
            500,
            60,
            "done",
            DAY + "12:02:00",
            DAY + "12:10:00",
        ),
        (
            "101",
            "7",
            "70",
            DAY + "12:19:00",
            "feed",
            600,
            700,
            70,
            "done",
            DAY + "12:20:00",
            DAY + "12:30:00",
        ),
        (
            "104",
            "8",
            "80",
            DAY + "12:41:00",
            "feed",
            400,
            500,
            60,
            "done",
            DAY + "12:42:00",
            DAY + "12:55:00",
        ),
    ]
    if getattr(request, "param", None) in {"bulk", "poorlocals"}:
        # Both local orders are older than more than the feed/assistant caps.
        # One local offer deliberately fails the configured income threshold.
        order_rows.append(
            ("105", DAY + "12:00:01", "1", "2", 1000, 1800, 5, 10, "done", 5, "")
        )
        bid_rows.append(
            (
                "105",
                "8",
                "80",
                DAY + "12:19:00",
                "feed",
                5,
                500,
                60,
                "done",
                DAY + "12:20:00",
                DAY + "12:55:00",
            )
        )
        if request.param == "poorlocals":
            for key in ("106", "107", "108", "109"):
                order_rows.append(
                    (key, DAY + "12:00:01", "1", "2", 1000, 1800, 5, 10, "done", 5, "")
                )
                bid_rows.append(
                    (
                        key,
                        "8",
                        "80",
                        DAY + "12:19:00",
                        "feed",
                        5,
                        500,
                        60,
                        "done",
                        DAY + "12:20:00",
                        DAY + "12:55:00",
                    )
                )
        for index in range(300):
            key = str(2000 + index)
            order_rows.append(
                (
                    key,
                    DAY + "12:00:10",
                    "2",
                    "1",
                    1000,
                    300,
                    2000,
                    2100,
                    "done",
                    2100,
                    "",
                )
            )
            bid_rows.append(
                (
                    key,
                    "8",
                    "80",
                    DAY + "12:19:00",
                    "feed",
                    2100,
                    500,
                    60,
                    "done",
                    DAY + "12:20:00",
                    DAY + "12:55:00",
                )
            )
    write_csv(
        raw / "orders.csv",
        [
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
        ],
        order_rows,
    )
    write_csv(
        raw / "bids.csv",
        [
            "order_id",
            "driver_id",
            "shift_id",
            "bid_ts",
            "source",
            "bid_price",
            "pickup_m",
            "pickup_s",
            "outcome",
            "accept_ts",
            "done_ts",
        ],
        bid_rows,
    )
    shift_rows = [
        ("70", "7", DAY + "11:00:00", DAY + "13:00:00", 2, 1000),
        ("80", "8", DAY + "11:00:00", DAY + "13:00:00", 1, 400),
    ]
    write_csv(
        raw / "shifts.csv",
        ["shift_id", "driver_id", "shift_start", "shift_end", "rides", "earnings"],
        shift_rows,
    )
    with source.connect() as db:
        db.executemany(
            "INSERT INTO distances VALUES(?,?,?)",
            [("1", "1", 0), ("2", "2", 0), ("1", "2", 1), ("2", "1", 1)],
        )
        db.executemany(
            """INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,NULL,?,?,NULL,?,1)""",
            [
                (
                    *r[:8],
                    "completed" if r[8] == "done" else "cancelled",
                    r[9] or None,
                    r[10] or None,
                )
                for r in order_rows
            ],
        )
        db.executemany(
            "INSERT INTO bids VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    r[0],
                    r[1],
                    r[3],
                    r[5],
                    r[6],
                    r[7],
                    r[4],
                    r[8],
                    r[9],
                    r[10],
                    r[10],
                    r[2],
                )
                for r in bid_rows
            ],
        )
        db.executemany(
            "INSERT INTO trips VALUES(?,?,?,?,?,?,?,NULL,1)",
            [
                (
                    r[0],
                    r[1],
                    r[9],
                    r[10],
                    r[5],
                    next(o[4] for o in order_rows if o[0] == r[0]) / 1000,
                    r[6] / 1000,
                )
                for r in bid_rows
            ],
        )
        db.executemany("INSERT INTO shifts VALUES(?,?,?,?,?,?)", shift_rows)
        db.executemany(
            "INSERT OR REPLACE INTO zone_slots(slot_start,zone,orders) VALUES(?,?,?)",
            [
                (DAY + "12:00:00", "1", 3),
                (DAY + "12:00:00", "2", 1),
                (DAY + "12:30:00", "1", 1),
            ],
        )
    models = tmp_path / "models"
    models.mkdir()
    city = CityNetwork(2)
    with torch.no_grad():
        for parameter in city.parameters():
            parameter.zero_()
        city.layers[-1].bias.fill_(np.log(10))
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
            "state_dict": city.state_dict(),
            "zones": ["1", "2"],
            "baseline": torch.ones(2, 7, 24),
            "train_end": "2025-12-18 00:00:00",
            "validation_end": "2025-12-20 00:00:00",
            "data_end": "2025-12-22 00:00:00",
            "economics": economics,
        },
        models / "city.pt",
    )
    pricing = BidNetwork(2)
    with torch.no_grad():
        for parameter in pricing.parameters():
            parameter.zero_()
    torch.save(
        {
            "version": 1,
            "state_dict": pricing.state_dict(),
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
    hashes = {
        path: sha(path)
        for path in [source.path, *raw.glob("*.csv"), *models.glob("*.pt")]
    }
    database = prepare_demo_database(source.path, tmp_path / "demo.sqlite3")
    app = create_demo_app(
        database,
        models,
        "123456",
        simulated_at=DAY + "12:00:30",
        worker_interval=0,
        replay=True,
    )
    with TestClient(app) as client:
        response = client.post(
            "/demo/connect", json={"driver_id": "23357", "pairing_code": "123456"}
        )
        assert response.status_code == 200, response.text
        client.headers["Authorization"] = "Bearer " + response.json()["access_token"]
        data = {"app": app, "client": client, "source": source.path, "hashes": hashes}
        seek(data, "12:00:30")
        yield data
    assert {path: sha(path) for path in hashes} == hashes


def post(replay, path, body):
    response = replay["client"].post(path, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def seek(replay, time):
    return post(
        replay, "/demo/simulation", {"at": DAY + time, "running": False, "speed": 1}
    )


def advance(replay, seconds):
    return post(replay, "/demo/simulation", {"advance_seconds": seconds})


def cards(replay):
    response = replay["client"].get("/demo/orders")
    assert response.status_code == 200, response.text
    return response.json()["orders"]


def source_id(card):
    return str(card.get("source_order_id", card["order_id"]))


def card_by_source(replay, key):
    return next(card for card in cards(replay) if source_id(card) == key)


def test_orders_appear_and_leave_at_recorded_creation_accept_without_cancelled_orders(
    replay,
):
    assert {source_id(card) for card in cards(replay)} == {"100"}
    advance(replay, 30)
    assert {source_id(card) for card in cards(replay)} == {"100"}
    key = card_by_source(replay, "100")["order_id"]
    advance(replay, 60)
    assert "100" not in {source_id(card) for card in cards(replay)}
    response = replay["client"].post(f"/demo/orders/{key}/accept", json={})
    assert response.status_code == 409
    advance(replay, 360)
    present = {source_id(card) for card in cards(replay)}
    assert "101" in present and "102" not in present and "104" not in present


def test_notification_toggle_is_independent_of_trip_and_allows_accept_when_muted(
    replay,
):
    client = replay["client"]
    before = client.get("/demo/session").json()
    post(replay, "/demo/notifications", {"enabled": False})
    muted = client.get("/demo/session").json()
    assert muted["notifications_enabled"] is False
    assert muted["status"] == before["status"]
    assert client.get("/me/notifications").json()["notifications"] == []
    order = card_by_source(replay, "100")
    post(replay, f"/demo/orders/{order['order_id']}/accept", {})
    active = client.get("/demo/session").json()
    assert active["active_order_id"] == order["order_id"]
    post(replay, "/demo/notifications", {"enabled": True})
    unmuted = client.get("/demo/session").json()
    assert unmuted["notifications_enabled"] is True
    assert unmuted["status"] == active["status"]
    assert unmuted["active_order_id"] == active["active_order_id"]


def test_muting_one_driver_hides_existing_notices_without_muting_other_driver(replay):
    client = replay["client"]
    other = post(
        replay, "/demo/connect", {"driver_id": "23358", "pairing_code": "123456"}
    )
    other_auth = {"Authorization": "Bearer " + other["access_token"]}
    replay["app"].state.assistant.process_notifications()
    assert client.get("/me/notifications").json()["notifications"]
    assert client.get("/me/notifications", headers=other_auth).json()["notifications"]
    post(replay, "/demo/notifications", {"enabled": False})
    assert client.get("/me/notifications").json()["notifications"] == []
    assert client.get("/me/notifications", headers=other_auth).json()["notifications"]
    assert (
        client.get("/demo/session", headers=other_auth).json()["notifications_enabled"]
        is True
    )


def test_selected_time_resets_only_replay_branch_and_keeps_auth(replay):
    order = card_by_source(replay, "100")
    post(replay, f"/demo/orders/{order['order_id']}/accept", {"price": 350})
    assert replay["client"].get("/demo/session").json()["active_order_id"]
    seek(replay, "12:00:30")
    session = replay["client"].get("/demo/session").json()
    assert session["active_order_id"] is None
    assert session["driver_id"] == "23357"
    order = card_by_source(replay, "100")
    assert order["offered_price"] == 300
    assert replay["client"].get("/demo/income").json()["completed_rides"] == 0
    with sqlite3.connect(replay["source"].as_uri() + "?mode=ro", uri=True) as db:
        assert (
            db.execute("SELECT driver_id FROM trips WHERE order_id='100'").fetchone()[0]
            == "7"
        )
        assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 5


def test_claim_suppresses_original_trip_without_rescheduling_next_driver_job(replay):
    engine = CityReplay(replay["app"].state.store)
    order = card_by_source(replay, "100")
    post(replay, f"/demo/orders/{order['order_id']}/accept", {"price": 350})
    advance(replay, 90)
    assert engine.order("100")["driver_id"] == "23357"
    waiting = engine.driver_state("7")
    assert waiting["status"] == "idle"
    assert waiting["suppressed_order_id"] == "100"
    assert waiting["next_archive_bid_at"] == DAY + "12:19:00"
    advance(replay, 8 * 60)
    assert engine.driver_state("7")["status"] == "idle"
    events = engine.events(DAY + "12:00:00")
    assert not any(
        event["order_id"] == "100"
        and event["kind"] in {"order_accepted", "order_completed"}
        for event in events
    )
    advance(replay, 9 * 60)
    assert engine.driver_state("7")["status"] == "available"
    advance(replay, 60)
    resumed = engine.driver_state("7")
    assert resumed["status"] == "on_trip" and resumed["order_id"] == "101"
    assert any(
        event["order_id"] == "101"
        and event["kind"] == "order_accepted"
        and event["at"] == DAY + "12:20:00"
        for event in engine.events(DAY + "12:18:00")
    )


def test_unknown_completion_is_not_given_an_invented_expiry_or_driver(replay):
    engine = CityReplay(replay["app"].state.store)
    advance(replay, 30)
    assert "103" not in {source_id(card) for card in cards(replay)}
    unknown = engine.order("103")
    assert unknown["status"] not in {"open", "accepted", "completed"}
    advance(replay, 30 * 60)
    assert "103" not in {source_id(card) for card in cards(replay)}
    assert not any(
        event["order_id"] == "103"
        and event["kind"] in {"order_accepted", "order_completed"}
        for event in engine.events(DAY + "12:00:00")
    )


def test_paused_clock_does_not_progress_on_reads(replay):
    client = replay["client"]
    before = client.get("/demo/session").json()["simulated_at"]
    for _ in range(3):
        cards(replay)
        client.get("/demo/income")
        client.get("/demo/simulation")
    assert client.get("/demo/session").json()["simulated_at"] == before


def test_replay_projection_does_not_duplicate_city_demand_counts(replay):
    store = replay["app"].state.store
    original = store.rows(
        "SELECT slot_start,zone,orders FROM zone_slots ORDER BY slot_start,zone"
    )
    archive_orders = store.rows("SELECT * FROM orders ORDER BY order_id")
    assert sum(row["orders"] for row in original) == 5
    advance(replay, 20 * 60)
    seek(replay, "12:00:30")
    advance(replay, 10 * 60)
    assert (
        store.rows(
            "SELECT slot_start,zone,orders FROM zone_slots ORDER BY slot_start,zone"
        )
        == original
    )
    assert store.rows("SELECT * FROM orders ORDER BY order_id") == archive_orders


def test_wall_clock_speed_and_pause_are_deterministic(replay, monkeypatch):
    from driver_demand.backend import replay_runtime

    clock = [1000.0]
    monkeypatch.setattr(
        replay_runtime, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    client = replay["client"]
    post(replay, "/demo/simulation", {"running": True, "speed": 1})
    before = pd.Timestamp(client.get("/demo/session").json()["simulated_at"])
    clock[0] += 7
    assert pd.Timestamp(
        client.get("/demo/session").json()["simulated_at"]
    ) == before + pd.Timedelta(seconds=7)
    post(replay, "/demo/simulation", {"running": True, "speed": 60})
    before = pd.Timestamp(client.get("/demo/session").json()["simulated_at"])
    clock[0] += 10
    assert pd.Timestamp(
        client.get("/demo/session").json()["simulated_at"]
    ) == before + pd.Timedelta(seconds=600)
    post(replay, "/demo/simulation", {"running": False})
    before = client.get("/demo/session").json()["simulated_at"]
    clock[0] += 100
    assert client.get("/demo/session").json()["simulated_at"] == before


def test_user_trip_auto_completes_at_due_time_before_large_time_step(replay):
    order = card_by_source(replay, "100")
    post(replay, f"/demo/orders/{order['order_id']}/accept", {"price": 350})
    advance(replay, 600)
    engine = CityReplay(replay["app"].state.store)
    completed = engine.order("100")
    assert (
        completed["status"] == "completed" and completed["done_at"] == DAY + "12:05:30"
    )
    income = replay["client"].get("/demo/income").json()
    assert income["completed_rides"] == 1 and income["gross_revenue"] == 350
    assert income["trips"][0]["done_ts"] == DAY + "12:05:30"
    session = replay["client"].get("/demo/session").json()
    assert session["active_order_id"] is None and session["zone"] == "2"


def test_archive_cancelled_order_is_excluded_from_every_demo_entry_point(replay):
    seek(replay, "12:01:30")
    client = replay["client"]
    assert "102" not in {source_id(card) for card in cards(replay)}
    assert client.post("/demo/orders/102/accept", json={}).status_code == 409
    assert client.post(
        "/me/assistant", json={"action": "bid", "order_id": "102"}
    ).status_code in {400, 422}
    offers = post(replay, "/me/assistant", {"action": "orders"})["orders"]
    assert all(offer["order_id"] != "102" for offer in offers)
    replay["app"].state.assistant.process_notifications()
    assert all(
        row["order_id"] != "102"
        for row in client.get("/me/notifications").json()["notifications"]
    )
    seek(replay, "12:07:30")
    advance(replay, 300)
    engine = CityReplay(replay["app"].state.store)
    assert engine.order("102") is None
    assert not any(row["order_id"] == "102" for row in engine.events(DAY + "12:00:00"))
    assert client.get("/demo/simulation").json()["stats"]["excluded_cancelled"] == 1
    income = replay["client"].get("/demo/income").json()
    assert income["completed_rides"] == 0 and income["gross_revenue"] == 0
    session = replay["client"].get("/demo/session").json()
    assert session["active_order_id"] is None and session["zone"] == "1"


def test_upgrade_releases_excluded_claim_but_preserves_its_audit(replay):
    runtime = replay["app"].state.demo
    seek(replay, "12:01:30")
    state = runtime.engine.snapshot()
    with runtime.store.connect() as db:
        db.execute(
            "INSERT INTO demo_replay_claims VALUES(?,'102','23357',?,250,0,0,NULL)",
            (state["run_id"], state["at"]),
        )
    runtime._put_state("23357", "on_trip", "1", "102")
    runtime._sync(force=True)
    session = replay["client"].get("/demo/session").json()
    assert session["status"] == "available" and session["active_order_id"] is None
    assert runtime.engine.claims() == []
    assert len(runtime.engine.claims(include_excluded=True)) == 1
    assert runtime.store.rows("SELECT * FROM demo_replay_claims WHERE order_id='102'")
    post(replay, "/demo/orders/100/accept", {})


@pytest.mark.parametrize("replay", ["bulk"], indirect=True)
def test_all_orders_feed_nearest_first_without_changing_assistant_caps(
    replay,
):
    seek(replay, "12:01:30")
    feed = cards(replay)
    assert len(feed) == 302
    assert {row["order_id"] for row in feed[:2]} == {"100", "105"}
    assert all(row["from_zone"] == "1" for row in feed[:2])
    assert all(row["from_zone"] == "2" for row in feed[2:])
    offers = post(replay, "/me/assistant", {"action": "orders"})["orders"]
    assert [row["order_id"] for row in offers[:2]] == ["100", "105"]
    assert offers[0]["profitable"] is True and offers[1]["profitable"] is False
    assert all(row["from_zone"] == "2" and row["profitable"] for row in offers[2:])
    # The current district, not the profile home district, drives the ranking.
    post(replay, "/demo/state", {"status": "available", "zone": "2"})
    feed = cards(replay)
    assert len(feed) == 302
    assert all(row["from_zone"] == "2" for row in feed[:300])
    assert all(row["from_zone"] == "1" for row in feed[300:])
    assert all(
        row["from_zone"] == "2"
        for row in post(replay, "/me/assistant", {"action": "orders"})["orders"]
    )


@pytest.mark.parametrize("replay", ["bulk"], indirect=True)
def test_feed_includes_distant_orders_and_uses_one_distance_per_zone(
    replay, monkeypatch
):
    seek(replay, "12:01:30")
    runtime = replay["app"].state.demo
    calls = []

    def distance(origin, destination, profile):
        calls.append((origin, destination))
        return (0, 0) if origin == destination else (100, 120)

    monkeypatch.setattr(runtime.assistant, "distance", distance)
    result = replay["client"].get("/demo/orders").json()
    assert result["available_count"] == len(result["orders"]) == 302
    assert result["sort"] == "pickup_distance_asc"
    assert sorted(calls) == [("1", "1"), ("1", "2")]
    assert all(row["pickup_km"] == 100 for row in result["orders"][2:])
    assert all(not row["profitable"] for row in result["orders"][2:])


def test_feed_orders_raw_distances_and_keeps_unknown_routes_last(replay, monkeypatch):
    runtime = replay["app"].state.demo
    template = runtime.engine.orders()[0]
    inputs = [
        ("older-far", "2", DAY + "11:58:00"),
        ("near-b", "3", DAY + "11:59:00"),
        ("near-a", "3", DAY + "11:59:00"),
        ("unknown", "4", DAY + "11:57:00"),
        ("nan", "5", DAY + "11:57:00"),
        ("infinite", "6", DAY + "11:57:00"),
        ("no-time", "7", DAY + "11:57:00"),
    ]
    rows = [
        dict(template, order_id=key, from_zone=zone, created_ts=at)
        for key, zone, at in inputs
    ]
    pickups = {
        "2": (1.234, 2),
        "3": (1.231, 2),
        "4": (None, None),
        "5": (float("nan"), 2),
        "6": (float("inf"), 2),
        "7": (1, None),
    }
    reads, quotes = [], []

    def orders(at=None, *, limit=200, **kwargs):
        reads.append((at, limit))
        return list(rows)

    def quote(row, profile, km, minutes, at):
        quotes.append((row["order_id"], str(at)))
        return {"recommended_price": 400}

    monkeypatch.setattr(runtime.engine, "orders", orders)
    monkeypatch.setattr(
        runtime.assistant, "distance", lambda origin, zone, profile: pickups[zone]
    )
    monkeypatch.setattr(runtime.assistant.pricing, "quote", quote)
    response = replay["client"].get("/demo/orders")
    assert response.status_code == 200, response.text
    result = response.json()
    feed = result["orders"]
    assert [row["order_id"] for row in feed[:3]] == ["near-a", "near-b", "older-far"]
    assert all(row["pickup_km"] == 1.23 for row in feed[:3])
    assert {row["order_id"] for row in feed[3:]} == {
        "unknown", "nan", "infinite", "no-time"
    }
    assert all(
        row["pickup_km"] is None
        and row["pickup_minutes"] is None
        and row["ai_recommended_price"] is None
        and not row["profitable"]
        for row in feed[3:]
    )
    assert len(reads) == 1 and reads[0][1] is None
    assert str(reads[0][0]) == result["simulated_at"]
    assert quotes == [(row["order_id"], result["simulated_at"]) for row in feed[:3]]


@pytest.mark.parametrize("replay", ["bulk"], indirect=True)
def test_active_trip_keeps_all_available_orders_visible_but_not_acceptible(replay):
    seek(replay, "12:01:30")
    post(replay, "/demo/orders/100/accept", {})
    response = replay["client"].get("/demo/orders").json()
    assert response["orders"][0]["order_id"] == "100"
    assert response["orders"][0]["status"] == "accepted"
    assert response["available_count"] == 301
    assert len(response["orders"]) == 302
    assert all(row["status"] == "open" for row in response["orders"][1:])
    assert replay["client"].post("/demo/orders/105/accept", json={}).status_code == 409


def test_unlimited_engine_query_crosses_10000_without_changing_bounded_queries(
    replay, monkeypatch
):
    engine = replay["app"].state.demo.engine
    # Exercise the SQL selection with a large lifecycle index without making
    # 10,001 model evaluations. Source CSV and archive tables stay untouched.
    with engine.connect() as db:
        template = dict(
            db.execute(
                "SELECT * FROM demo_replay_lifecycles WHERE order_id='100'"
            ).fetchone()
        )
        columns = list(template)
        rows = []
        for index in range(10001):
            row = dict(template, order_id=f"large-{index:05d}")
            rows.append(tuple(row[column] for column in columns))
        db.executemany(
            f"INSERT INTO demo_replay_lifecycles ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
            rows,
        )
    monkeypatch.setattr(engine, "_order", lambda db, key, run, at: {"order_id": key})
    assert len(engine.orders(limit=None)) == 10002
    assert len(engine.orders(limit=20000)) == 10000
    assert len(engine.orders(limit=50)) == 50
    assert engine.orders(limit=0) == []


@pytest.mark.parametrize(
    "pickup",
    [(None, None), (float("nan"), 1), (1, None), (1, float("inf"))],
)
def test_unknown_pickup_never_accepts_order(replay, monkeypatch, pickup):
    runtime = replay["app"].state.demo
    monkeypatch.setattr(runtime.assistant, "distance", lambda *args: pickup)
    response = replay["client"].post("/demo/orders/100/accept", json={})
    assert response.status_code in (400, 422)
    assert runtime.active_order("23357") is None


@pytest.mark.parametrize("replay", ["bulk"], indirect=True)
def test_standard_assistant_keeps_its_existing_ranking_without_replay_hook(replay):
    seek(replay, "12:01:30")
    assistant = replay["app"].state.assistant
    runtime = assistant.replay_runtime
    del assistant.replay_runtime
    try:
        # Same rows and economics, ordinary production path: newest 250 first,
        # then profitability. The demo-specific district rule does not apply.
        offers = assistant.profitable_orders("23357", pd.Timestamp(DAY + "12:01:30"))[
            "orders"
        ]
        assert offers and all(row["from_zone"] == "2" for row in offers)
    finally:
        assistant.replay_runtime = runtime
    assert replay["app"].state.store.rows(
        "SELECT status FROM orders WHERE order_id='102'"
    ) == [{"status": "cancelled"}]


@pytest.mark.parametrize("replay", ["bulk"], indirect=True)
def test_projection_cap_keeps_each_connected_district_candidates(replay, monkeypatch):
    from driver_demand.backend import replay_runtime

    # Lower only the projection's global budget, not its local250 or the
    # assistant250 caps, to exercise the >10000-order path economically.
    monkeypatch.setattr(replay_runtime, "PROJECTION_OPEN_LIMIT", 1)
    seek(replay, "12:01:30")
    offers = post(replay, "/me/assistant", {"action": "orders"})["orders"]
    assert [row["order_id"] for row in offers[:2]] == ["100", "105"]
    runtime = replay["app"].state.demo
    projected = runtime.read_store.rows("SELECT order_id FROM orders")
    assert len(projected) == len({row["order_id"] for row in projected})
    before = replay["client"].get("/demo/session").json()["simulated_at"]
    post(replay, "/demo/state", {"status": "available", "zone": "2"})
    offers = post(replay, "/me/assistant", {"action": "orders"})["orders"]
    assert len(offers) == 20 and all(row["from_zone"] == "2" for row in offers)
    assert replay["client"].get("/demo/session").json()["simulated_at"] == before


@pytest.mark.parametrize("replay", ["poorlocals"], indirect=True)
def test_local_unprofitable_cards_do_not_suppress_profitable_remote_notifications(
    replay,
):
    seek(replay, "12:02:01")  # The one profitable local order was taken at12:02.
    assistant = replay["app"].state.assistant
    first_five = assistant.profitable_orders(
        "23357", pd.Timestamp(DAY + "12:02:01"), limit=5
    )["orders"]
    assert len(first_five) == 5
    assert all(row["from_zone"] == "1" and not row["profitable"] for row in first_five)
    assistant.process_notifications()
    notices = replay["client"].get("/me/notifications").json()["notifications"]
    assert len(notices) == 5
    assert all(row["from_zone"] == "2" and row["profitable"] for row in notices)


def test_all_seven_assistant_functions_work_in_retrospective_demo(replay):
    order = card_by_source(replay, "100")
    queries = [
        {"action": "waiting_zone"},
        {"action": "shift_plan"},
        {"action": "orders"},
        {"action": "bid", "order_id": order["order_id"]},
        {
            "action": "after_dropoff",
            "dropoff_zone": "2",
            "dropoff_ts": DAY + "12:10:00",
        },
        {"action": "break"},
        {"action": "daily_report", "date": "2025-12-10"},
    ]
    for query in queries:
        result = post(replay, "/me/assistant", query)
        assert result["action"] == query["action"]
        assert result["retrospective_demo"] is True and result["warnings"]
        assert result["speech_text"]
        if query["action"] == "bid":
            assert result["recommended_price"] == order["ai_recommended_price"]


def test_simulation_controls_require_auth_and_reject_outside_archive(replay):
    client = replay["client"]
    assert (
        client.get("/demo/simulation", headers={"Authorization": ""}).status_code == 401
    )
    assert (
        client.post(
            "/demo/simulation", headers={"Authorization": ""}, json={"running": True}
        ).status_code
        == 401
    )
    before = replay["client"].get("/demo/session").json()["simulated_at"]
    response = replay["client"].post(
        "/demo/simulation", json={"at": "2030-01-01 12:00:00"}
    )
    assert response.status_code in {400, 422}
    assert replay["client"].get("/demo/session").json()["simulated_at"] == before
