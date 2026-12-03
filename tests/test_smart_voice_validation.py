"""Bounded smart voice checks use tiny private databases and no model weights."""

from concurrent.futures import ThreadPoolExecutor
import sqlite3
import time
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from driver_demand.backend import replay_runtime
from driver_demand.backend.replay_runtime import ReplayRuntime
from driver_demand.backend.schemas import DriverProfile
from driver_demand.backend.storage import Store


def at(clock):
    return "2025-12-10 " + clock


def forbidden(*args, **kwargs):
    raise AssertionError("Voice validation must not call the heavy runtime path")


@pytest.fixture
def runtime(tmp_path):
    source = Store(tmp_path / "archive.sqlite3")
    with source.connect() as db:
        for key, origin, destination, created, accepted, done in [
            ("100", "1", "2", "12:00:00", "12:02:00", "12:15:00"),
            ("101", "2", "1", "12:05:00", "12:20:00", "12:30:00"),
            ("102", "2", "1", "12:04:00", "12:21:00", "12:31:00"),
        ]:
            db.execute(
                """INSERT INTO orders(order_id,created_ts,from_zone,to_zone,
                trip_distance_m,trip_duration_s,passenger_price,recommended_price,
                status,final_price,historical) VALUES(?,?,?,?,3000,600,500,550,'completed',550,1)""",
                (key, at(created), origin, destination),
            )
            db.execute(
                "INSERT INTO bids VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, "archive-driver", at(created), 550, 1000, 60, "feed", "done",
                 at(accepted), at(done), at(done), "archive-shift"),
            )
    source.add_coverage("2025-12-10 00:00:00", "2025-12-11 00:00:00")
    store = Store(tmp_path / "demo.sqlite3")
    store.set_metadata("demo_simulator", True)
    store.set_metadata("demo_source", str(source.path))
    assistant = SimpleNamespace(
        city=SimpleNamespace(zones=["1", "2"], forecast=forbidden),
        pricing=SimpleNamespace(quote=forbidden),
    )
    rt = ReplayRuntime(
        SimpleNamespace(state=SimpleNamespace(store=store, assistant=assistant)),
        initial_at=at("12:01:00"),
    )
    store.create_driver("7", DriverProfile(home_zone="1"))
    rt.engine.claim("100", "7", pickup_km=0, pickup_seconds=0)
    rt._put_state("7", "on_trip", "1", "100")
    rt.engine.advance(at("12:09:00"))
    rt._sync(force=True)
    offer = {
        "id": "voice-test", "run_id": rt.run_id,
        "current_order_id": "100", "order_id": "101",
        "deadline": time.monotonic() + 30,
        "speech_text": "test",
        "voice_economics": {"hourly": 2500.0, "pickup_km": 1.25},
        "order": {
            "order_id": "101", "offered_price": 500, "trip_minutes": 10,
            "trip_distance_km": 3, "to_zone": "1", "from_zone": "2",
            "estimated_revenue_per_busy_hour": 2500.0, "income_basis": "gross_revenue",
            "pickup_km": 1.25, "pickup_minutes": 2.0,
            "pickup_estimate_source": "test", "pickup_estimate_description": "test",
            "pickup_estimate_count": 1,
        },
    }
    rt.smart_offers.pending["7"] = offer
    with store.connect() as db:
        db.execute(
            "INSERT INTO demo_smart_offers VALUES(?,?,?,?,?,'shown')",
            (offer["id"], rt.run_id, "7", "100", "101"),
        )
    return rt


def check(rt):
    return rt.validate_smart_offer("7", "voice-test")


def test_voice_check_does_not_wait_for_runtime_lock_or_use_heavy_methods(runtime, monkeypatch):
    for obj, names in [
        (runtime, ("_sync", "_at", "_card", "active_order")),
        (runtime.engine, ("connect", "claims", "order", "snapshot")),
        (runtime.store, ("connect", "profile")),
        (runtime.smart_offers, ("_estimate", "_card", "validate", "dismiss")),
    ]:
        for name in names:
            monkeypatch.setattr(obj, name, forbidden)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with runtime.lock:
            result = pool.submit(check, runtime).result(timeout=2)
    assert 0 < result["remaining_seconds"] <= 30


def test_voice_check_uses_one_bounded_readonly_connection_and_closes_it(runtime, monkeypatch):
    real_connect = sqlite3.connect
    connections, statements = [], []

    def connect(database, **kwargs):
        assert database.endswith("?mode=ro")
        assert kwargs["uri"] is True
        assert 0 < kwargs["timeout"] <= 0.5
        db = real_connect(database, **kwargs)
        db.set_trace_callback(statements.append)
        connections.append(db)
        return db

    monkeypatch.setattr(replay_runtime.sqlite3, "connect", connect)
    check(runtime)
    assert len(connections) == 1
    sql = [" ".join(value.upper().split()) for value in statements]
    assert "BEGIN" in sql
    assert len([value for value in sql if value.startswith("SELECT")]) == 8
    assert any("ATTACH DATABASE" in value and "?MODE=RO" in value for value in sql)
    assert not any(value.startswith(("INSERT", "UPDATE", "DELETE")) for value in sql)
    assert not any("DEMO_PROJECTION" in value for value in sql)
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")


@pytest.mark.parametrize("change", [
    "run", "memory_run", "disabled", "hourly_goal", "pickup_limit", "claimed",
    "completed", "due", "queued", "future_queue", "missing_profile",
    "missing_period", "missing_bounds", "closed_audit", "day_end", "expired",
    "missing_economics",
])
def test_live_changes_reject_voice_before_an_action(runtime, change):
    rt = runtime
    if change == "run":
        rt.engine.seek(at("12:09:00"))
    elif change == "memory_run":
        rt.run_id = "different-run"
    elif change in {"disabled", "hourly_goal", "pickup_limit"}:
        field, value = {
            "disabled": ("notifications_enabled", False),
            "hourly_goal": ("minimum_net_per_hour", 2500.001),
            "pickup_limit": ("max_pickup_km", 1.249),
        }[change]
        rt.store.update_profile("7", rt.store.profile("7").model_copy(update={field: value}))
    elif change == "claimed":
        rt.engine.claim("101", "8")
    elif change == "completed":
        rt.engine.complete("100", "7")
    elif change == "due":
        rt.engine.advance(at("12:11:00"))  # Still accepted in DB; scheduled trip time ended.
    elif change in {"queued", "future_queue"}:
        rt.engine.claim("102", "7", after_order_id="100")
        if change == "future_queue":
            with rt.store.connect() as db:
                db.execute("UPDATE demo_replay_queue SET started_ts=?", (at("12:10:00"),))
    elif change.startswith("missing_") and change != "missing_economics":
        table = {"missing_profile": "drivers", "missing_period": "demo_replay_run_periods",
                 "missing_bounds": "demo_replay_meta"}[change]
        with rt.store.connect() as db:
            db.execute("DELETE FROM " + table)
    elif change == "closed_audit":
        with rt.store.connect() as db:
            db.execute("UPDATE demo_smart_offers SET status='expired'")
    elif change == "day_end":
        with rt.store.connect() as db:
            db.execute("UPDATE demo_replay_run_periods SET start_at='2025-12-09 12:00:00'")
    elif change == "expired":
        rt.smart_offers.pending["7"]["deadline"] = time.monotonic() - 0.1
    elif change == "missing_economics":
        del rt.smart_offers.pending["7"]["voice_economics"]
    with pytest.raises(HTTPException) as error:
        check(rt)
    assert error.value.status_code == 409


@pytest.mark.parametrize("change", ["dismiss", "replacement", "ttl", "run"])
def test_pending_identity_and_deadline_are_rechecked_after_database_reads(runtime, monkeypatch, change):
    original = runtime.engine._order
    changed = False

    def read(*args, **kwargs):
        nonlocal changed
        row = original(*args, **kwargs)
        if not changed:
            changed = True
            offer = runtime.smart_offers.pending["7"]
            if change == "dismiss":
                runtime.smart_offers.pending.pop("7")
            elif change == "replacement":
                runtime.smart_offers.pending["7"] = dict(offer)
            elif change == "ttl":
                offer["deadline"] = time.monotonic() - 1
            else:
                runtime.run_id = "changed"
        return row

    monkeypatch.setattr(runtime.engine, "_order", read)
    with pytest.raises(HTTPException) as error:
        check(runtime)
    assert error.value.status_code == 409


@pytest.mark.parametrize("hourly,pickup,goal,maximum,valid", [
    (349.996, 1.25, 349.998, 5, False),
    (350.004, 1.25, 350.002, 5, True),
    (2500, 1.254, 350, 1.252, False),
    (2500, 1.246, 350, 1.248, True),
])
def test_exact_offer_economics_respect_fractional_profile_thresholds(
    runtime, hourly, pickup, goal, maximum, valid
):
    offer = runtime.smart_offers.pending["7"]
    offer["voice_economics"] = {"hourly": hourly, "pickup_km": pickup}
    offer["order"]["estimated_revenue_per_busy_hour"] = round(hourly, 2)
    offer["order"]["pickup_km"] = round(pickup, 2)
    runtime.store.update_profile("7", DriverProfile(
        minimum_net_per_hour=goal, max_pickup_km=maximum
    ))
    if valid:
        assert check(runtime)["remaining_seconds"] > 0
    else:
        with pytest.raises(HTTPException) as error:
            check(runtime)
        assert error.value.status_code == 409


def test_poll_saves_exact_economics_privately_at_the_same_clock_instant(runtime, monkeypatch):
    card = dict(runtime.smart_offers.pending["7"]["order"])
    runtime.smart_offers.pending.clear()
    with runtime.store.connect() as db:
        db.execute("DELETE FROM demo_smart_offers")
    instants = []

    def select(driver, current, moment):
        instants.append(moment)
        return card

    def estimate(driver, zone, *, at):
        instants.append(at)
        return {"km": 1.254, "minutes": 2.345}

    monkeypatch.setattr(runtime.smart_offers, "_select_card", select)
    monkeypatch.setattr(runtime.smart_offers, "_estimate", estimate)
    result = runtime.smart_offers.poll("7")
    exact = runtime.smart_offers.pending["7"]["voice_economics"]
    assert exact == {"hourly": 500 / ((2.345 + 10) / 60), "pickup_km": 1.254}
    assert instants[0] == instants[1]
    assert "voice_economics" not in result["offer"]
    assert "voice_economics" not in result["offer"]["order"]


def test_database_failure_is_bounded_generic_and_connection_is_closed(runtime, monkeypatch):
    real_connect = sqlite3.connect
    connections = []

    class BrokenRead(sqlite3.Connection):
        def execute(self, statement, *args, **kwargs):
            if "SELECT r.run_id" in statement:
                raise sqlite3.OperationalError("private/path/database.sqlite3")
            return super().execute(statement, *args, **kwargs)

    def connect(*args, **kwargs):
        db = real_connect(*args, factory=BrokenRead, **kwargs)
        connections.append(db)
        return db

    monkeypatch.setattr(replay_runtime.sqlite3, "connect", connect)
    with pytest.raises(HTTPException) as error:
        check(runtime)
    assert error.value.status_code == 503
    assert "private" not in error.value.detail
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")
