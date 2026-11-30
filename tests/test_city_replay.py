from concurrent.futures import ThreadPoolExecutor
import hashlib
import sqlite3

import pytest

from driver_demand.backend.city_replay import CityReplay
from driver_demand.backend.storage import Store
from driver_demand.data import DataError


def ts(value):
    return "2025-12-01 " + value


@pytest.fixture
def replay(tmp_path):
    source = Store(tmp_path / "source.sqlite3")
    with source.connect() as db:
        for key, created, status, cancel in [
            ("100", "12:00:00", "completed", None),
            ("101", "12:05:00", "completed", None),
            ("102", "12:01:00", "cancelled", "12:08:00"),
            ("103", "12:00:01", "completed", None),  # Missing winner/timestamps.
        ]:
            db.execute(
                """INSERT INTO orders(order_id,created_ts,from_zone,to_zone,
              trip_distance_m,trip_duration_s,passenger_price,recommended_price,
              status,final_price,updated_ts,historical) VALUES(?,?,'1','2',1000,300,200,250,?,220,?,1)""",
                (key, ts(created), status, ts(cancel) if cancel else None),
            )
        for key, bid, accept, done in [
            ("100", "12:01:00", "12:02:00", "12:10:00"),
            ("101", "12:19:00", "12:20:00", "12:30:00"),
        ]:
            db.execute(
                "INSERT INTO bids VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key,
                    "7",
                    ts(bid),
                    220,
                    1000,
                    60,
                    "feed",
                    "done",
                    ts(accept),
                    ts(done),
                    ts(done),
                    "1",
                ),
            )
        # An eventual decline has no resolution timestamp in CSV.
        db.execute(
            "INSERT INTO bids VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "100",
                "8",
                ts("12:01:10"),
                250,
                1000,
                60,
                "feed",
                "decline",
                None,
                None,
                ts("12:02:00"),
                "2",
            ),
        )
        db.execute(
            "INSERT INTO bids VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "102",
                "9",
                ts("12:02:00"),
                230,
                1000,
                60,
                "feed",
                "cancel",
                ts("12:03:00"),
                None,
                ts("12:03:00"),
                "3",
            ),
        )
        db.execute(
            "INSERT INTO shifts VALUES('1','7',?, ?,2,440)",
            (ts("11:50:00"), ts("13:00:00")),
        )
        db.execute(
            "INSERT INTO trips VALUES('historic','legacy',?, ?,123,2,0,NULL,0)",
            (ts("11:00:00"), ts("11:30:00")),
        )
    source.add_coverage("2025-12-01 00:00:00", "2025-12-02 00:00:00")
    destination = Store(tmp_path / "demo.sqlite3")
    with sqlite3.connect(source.path) as original, sqlite3.connect(
        destination.path
    ) as copy:
        original.backup(copy)
    destination.set_metadata("demo_simulator", True)
    destination.set_metadata("demo_source", str(source.path))
    engine = CityReplay(destination)
    return source, destination, engine


def test_timeline_boundaries_and_unknown_lifecycles(replay):
    source, destination, engine = replay
    assert engine.bounds()["coverage"] == {
        "orders_total": 4,
        "orders_with_timed_lifecycle": 2,
        "orders_with_unknown_lifecycle": 1,
        "archive_acceptances": 2,
        "excluded_cancelled": 1,
    }
    assert engine.bounds()["start"] == "2025-12-01 00:00:00"
    assert engine.bounds()["end"] == "2025-12-01 23:59:59.999999"
    engine.seek(ts("12:01:00"))
    assert {row["order_id"] for row in engine.orders()} == {"100"}
    assert engine.order("101") is None
    assert engine.order("103")["status"] == "unknown"
    assert engine.order("100")["final_price"] is None
    assert engine.order("100")["expires_ts"] == ts("12:02:00")
    engine.advance(ts("12:02:00"))
    assert engine.order("100")["status"] == "accepted"
    assert "100" not in {row["order_id"] for row in engine.orders()}
    with pytest.raises(DataError):
        engine.claim("100", "23357")
    with pytest.raises(DataError):
        engine.claim("103", "23357")
    engine.advance(ts("12:08:00"))
    assert engine.order("102") is None
    engine.advance(ts("12:10:00"))
    assert engine.order("100")["status"] == "completed"
    assert engine.order("100")["final_price"] == 220


def test_takeover_suppresses_only_original_trip_and_next_trip_stays_exact(replay):
    _, _, engine = replay
    engine.seek(ts("12:01:30"))
    claim = engine.claim("100", "23357", 230, pickup_km=1, pickup_seconds=60)
    assert claim["driver_id"] == "23357" and claim["price"] == 230
    engine.advance(ts("12:12:00"))
    assert engine.driver_state("7")["status"] == "idle"
    assert engine.driver_state("7")["zone"] is None
    assert engine.driver_state("23357")["status"] == "on_trip"
    events = engine.events(ts("12:01:29"))
    assert any(row["kind"] == "order_claimed" for row in events)
    assert not any(
        row["order_id"] == "100"
        and row["kind"] in {"order_accepted", "order_completed"}
        for row in events
    )
    assert (
        engine.order("100")["status"] == "accepted"
    )  # Not auto-finished at archive time.
    engine.complete("100", "23357")
    engine.advance(ts("12:19:00"))
    assert engine.driver_state("7")["status"] == "available"
    engine.advance(ts("12:20:00"))
    assert engine.driver_state("7")["status"] == "on_trip"
    assert engine.driver_state("7")["order_id"] == "101"
    engine.advance(ts("12:30:00"))
    assert engine.driver_state("7")["zone"] == "2"
    assert engine.order("101")["assigned_driver_id"] == "7"


def test_seek_isolated_runs_persist_and_source_is_readonly(replay):
    source, destination, engine = replay
    source_hash = hashlib.sha256(source.path.read_bytes()).hexdigest()
    initial_count = source.rows("SELECT COUNT(*) n FROM orders")[0]["n"]
    engine.seek(ts("12:01:30"))
    run_one = engine.snapshot()["run_id"]
    engine.claim("100", "23357")
    restored = CityReplay(destination)
    assert restored.snapshot()["run_id"] == run_one
    assert restored.claims("23357")[0]["order_id"] == "100"
    restored.seek(ts("12:01:30"))
    assert restored.snapshot()["run_id"] != run_one
    assert restored.claims() == []
    assert restored.order("100")["status"] == "open"
    assert destination.rows("SELECT COUNT(*) n FROM demo_replay_claims")[0]["n"] == 1
    assert (
        destination.rows("SELECT fare FROM trips WHERE order_id='historic'")[0]["fare"]
        == 123
    )
    with engine.connect() as db, pytest.raises(
        sqlite3.OperationalError, match="readonly"
    ):
        db.execute("UPDATE archive.orders SET passenger_price=1")
    assert source.rows("SELECT COUNT(*) n FROM orders")[0]["n"] == initial_count
    assert hashlib.sha256(source.path.read_bytes()).hexdigest() == source_hash
    with pytest.raises(DataError):
        CityReplay(source)


def test_cancelled_archive_order_never_enters_simulation(replay):
    source, _, engine = replay
    source_hash = hashlib.sha256(source.path.read_bytes()).hexdigest()
    engine.seek(ts("12:01:30"))
    assert engine.order("102") is None
    assert "102" not in {row["order_id"] for row in engine.orders()}
    with pytest.raises(DataError):
        engine.claim("102", "23357")
    engine.advance(ts("12:08:00"))
    with pytest.raises(DataError):
        engine.complete("102", "23357")
    assert not any(row["order_id"] == "102" for row in engine.events(ts("12:00:00")))
    assert engine.driver_state("9")["status"] != "on_trip"
    assert engine.stats()["excluded_cancelled"] == 1
    assert hashlib.sha256(source.path.read_bytes()).hexdigest() == source_hash


def test_old_cache_migrates_but_keeps_cancelled_claim_audit(replay):
    source, destination, engine = replay
    source_hash = hashlib.sha256(source.path.read_bytes()).hexdigest()
    engine.seek(ts("12:01:30"))
    before = engine.snapshot()
    with destination.connect() as db:
        db.execute("DELETE FROM demo_replay_meta WHERE key='simulation_filter_version'")
        db.execute(
            "INSERT INTO demo_replay_lifecycles VALUES('102',?,'1',?,'cancelled',?,'9')",
            (ts("12:01:00"), ts("12:08:00"), ts("12:03:00")),
        )
        db.execute(
            "INSERT INTO demo_replay_accepts VALUES('102','9',?,?,NULL,230,1000,60)",
            (ts("12:02:00"), ts("12:03:00")),
        )
        db.execute(
            "INSERT INTO demo_replay_bid_events VALUES('102','9',?,230)",
            (ts("12:02:00"),),
        )
        db.execute(
            "INSERT INTO demo_replay_claims VALUES(?,'102','23357',?,230,1,60,NULL)",
            (before["run_id"], before["at"]),
        )
    restored = CityReplay(destination)
    assert restored.snapshot() == before
    assert restored.claims() == []
    audit = restored.claims(include_excluded=True)
    assert len(audit) == 1 and audit[0]["excluded_from_replay"] is True
    assert audit[0]["driver_id"] == "23357" and audit[0]["price"] == 230
    assert restored.stats()["taken_by_user"] == 0
    assert restored.driver_state("23357")["status"] != "on_trip"
    assert destination.rows("SELECT COUNT(*) n FROM demo_replay_claims")[0]["n"] == 1
    for table in (
        "demo_replay_lifecycles",
        "demo_replay_accepts",
        "demo_replay_bid_events",
    ):
        assert not destination.rows(f"SELECT * FROM {table} WHERE order_id='102'")
    # The old, excluded claim cannot leave the driver permanently busy.
    assert restored.claim("100", "23357")["status"] == "accepted"
    restored.advance(ts("12:08:00"))
    assert not any(row["order_id"] == "102" for row in restored.events(ts("12:00:00")))
    assert hashlib.sha256(source.path.read_bytes()).hexdigest() == source_hash


def test_priority_zone_is_applied_before_candidate_limit(replay, tmp_path):
    source, _, _ = replay
    with source.connect() as db:
        for index in range(300):
            key = str(2000 + index)
            db.execute(
                """INSERT INTO orders(order_id,created_ts,from_zone,to_zone,trip_distance_m,
              trip_duration_s,passenger_price,recommended_price,status,final_price,historical)
              VALUES(?,?,'2','1',1000,300,200,250,'completed',220,1)""",
                (key, ts("12:00:30")),
            )
            db.execute(
                "INSERT INTO bids VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key,
                    "7",
                    ts("12:39:00"),
                    220,
                    1000,
                    60,
                    "feed",
                    "done",
                    ts("12:40:00"),
                    ts("12:50:00"),
                    ts("12:50:00"),
                    "1",
                ),
            )
    fresh = Store(tmp_path / "ranked.sqlite3")
    fresh.set_metadata("demo_simulator", True)
    fresh.set_metadata("demo_source", str(source.path))
    engine = CityReplay(fresh)
    engine.seek(ts("12:01:30"))
    assert "100" not in {row["order_id"] for row in engine.orders(limit=250)}
    for limit in (50, 250):
        ranked = engine.orders(limit=limit, priority_zone="1")
        assert len(ranked) == limit and ranked[0]["order_id"] == "100"
        assert all(row["from_zone"] == "2" for row in ranked[1:])


def test_no_future_or_invented_resolution_events(replay):
    _, _, engine = replay
    engine.seek(ts("12:01:30"))
    events = engine.events(ts("12:00:00"))
    assert all(row["at"] <= ts("12:01:30") for row in events)
    assert [row for row in events if row["driver_id"] == "8"] == [
        {
            "at": ts("12:01:10"),
            "kind": "bid_submitted",
            "order_id": "100",
            "driver_id": "8",
            "price": 250,
        }
    ]
    with pytest.raises(DataError):
        engine.events(ts("12:00:00"), ts("12:02:00"))
    with pytest.raises(DataError):
        engine.orders(ts("12:02:00"))
    with pytest.raises(DataError):
        engine.advance(ts("12:00:00"))
    with pytest.raises(DataError):
        engine.seek("2025-11-30 23:59:59")


def test_atomic_claim_exact_timestamp_and_driver_busy(replay):
    _, _, engine = replay
    engine.seek(ts("12:01:59.999999"))

    def accept(driver):
        try:
            return engine.claim("100", driver)["driver_id"]
        except DataError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = list(pool.map(accept, ["23357", "23358"]))
    assert sum(winner is not None for winner in winners) == 1
    winner = next(winner for winner in winners if winner)
    with pytest.raises(DataError):
        engine.claim("102", winner)
    with pytest.raises(DataError):
        engine.complete("100", "unrelated")
    engine.advance(seconds=0.000001)
    assert engine.snapshot()["at"] == ts("12:02:00")
    assert engine.order("100")["assigned_driver_id"] == winner
