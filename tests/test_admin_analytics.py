"""Operator totals and complete waiting lists share one archive-clock instant."""

from types import SimpleNamespace
import pytest

from driver_demand.backend.admin_analytics import (
    archive_throughput,
    completed_totals,
    open_orders,
    replay_period,
    waiting_drivers,
)
from driver_demand.backend.city_replay import CityReplay
from driver_demand.backend.demo_api import prepare_demo_database
from driver_demand.backend.storage import Store
from driver_demand.data import DataError
from test_replay_demo import DAY, advance, post, replay, seek
from test_server_panel import admin
from test_smart_offers import begin, poll, respond


def capture(data):
    client, headers = admin(data)
    response = client.get("/demo/admin/snapshot", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_waiting_drivers_include_active_archive_shifts_and_app_but_exclude_busy(replay):
    seek(replay, "12:03:00")
    data = capture(replay)
    drivers = {r["driver_id"]: r for r in data["drivers"]}
    assert set(drivers) == {"8", "23357"}  # 7 is on the archived trip 100.
    assert drivers["8"]["source"] == "archive"
    assert drivers["8"]["zone"] is None
    assert drivers["8"]["evidence_at"] is None
    assert drivers["8"]["waiting_seconds"] == 63 * 60
    assert drivers["8"]["shift_start"] == DAY + "11:00:00"
    assert drivers["8"]["next_archive_event_at"] == DAY + "12:41:00"
    assert drivers["23357"]["source"] == "app"
    assert drivers["23357"]["zone"] == "1"
    assert drivers["23357"]["profile"]["minimum_net_per_hour"] == 350
    assert (
        data["drivers_total"] == data["simulation"]["stats"]["available_drivers"] == 2
    )
    assert len(data["clients"]) == 1
    client, headers = admin(replay)
    details = client.get("/demo/admin/drivers/7", headers=headers).json()
    assert details["driver"]["status"] == "on_trip"
    assert details["trips"] == []  # future CSV completion at 12:10 is not history.
    assert all(r["bid_ts"] <= DAY + "12:03:00" for r in details["bids"])


def test_stolen_npc_is_waiting_and_app_driver_metrics_are_personal(replay):
    post(replay, "/demo/orders/100/accept", {"price": 345})
    first = capture(replay)
    waiting = {r["driver_id"]: r for r in first["drivers"]}
    assert set(waiting) == {"7", "8"}
    assert waiting["7"]["status"] == "idle"
    assert waiting["7"]["suppressed_order_id"] == "100"
    assert waiting["7"]["zone"] is None  # a stolen trip cannot invent its dropoff.
    assert waiting["7"]["next_archive_event_at"] == DAY + "12:19:00"
    post(replay, "/demo/orders/100/complete", {})
    data = capture(replay)
    driver = next(r for r in data["drivers"] if r["source"] == "app")
    assert driver["zone"] == "2" and driver["waiting_seconds"] == 0
    assert driver["completed_in_run"] == 1 and driver["revenue_in_run"] == 345
    assert (
        next(r for r in data["drivers"] if r["driver_id"] == "7")["completed_in_run"]
        == 0
    )


def test_app_profile_overrides_same_archive_id_and_break_is_not_free(replay):
    other = post(replay, "/demo/connect", {"driver_id": "7", "pairing_code": "123456"})
    auth = {"Authorization": "Bearer " + other["access_token"]}
    rows = [r for r in capture(replay)["drivers"] if r["driver_id"] == "7"]
    assert len(rows) == 1 and rows[0]["source"] == "app"
    replay["client"].post(
        "/demo/state", json={"status": "break"}, headers=auth
    ).raise_for_status()
    assert "7" not in {r["driver_id"] for r in capture(replay)["drivers"]}
    assert len(capture(replay)["clients"]) == 2


def test_chart_immediately_covers_whole_selected_csv_day_and_does_not_follow_clock(replay):
    seek(replay, "12:01:00")
    chart = capture(replay)["throughput"]
    assert chart["start_at"] == DAY + "00:00:00"
    assert chart["end_at"] == "2025-12-11 00:00:00"
    assert chart["totals"] == {"started": 3, "completed": 3}
    assert chart["carried_in"] == 0 and chart["start_known"] is True
    assert chart["source"] == "csv_archive" and chart["bounds"] == "[start,end)"
    assert chart["buckets"][-1]["cumulative_completed"] == 3
    assert sum(r["started"] for r in chart["buckets"]) == 3
    assert chart["mode"] == "histogram" and len(chart["buckets"]) <= 120
    advance(replay, 540)
    assert capture(replay)["throughput"] == chart
    seek(replay, "12:06:00")
    assert capture(replay)["throughput"] == chart
    advance(replay, 12 * 3600)  # A large step stops at the selected day's end.
    state = capture(replay)["simulation"]
    assert state["period_finished"] and not state["running"]
    assert state["simulated_at"].startswith(DAY + "23:59:59")
    assert capture(replay)["throughput"] == chart


def test_claims_queue_and_shifted_completions_do_not_change_csv_chart(replay):
    chart = capture(replay)["throughput"]
    assert chart["totals"] == {"started": 3, "completed": 3}
    rt = begin(replay)
    respond(replay, poll(replay)["offer"], {"action": "accept"})
    assert rt.engine.order("101")["status"] == "queued"
    assert capture(replay)["throughput"] == chart
    advance(replay, 120)
    assert capture(replay)["throughput"] == chart
    advance(replay, 500)
    assert capture(replay)["throughput"] == chart
    advance(replay, 20)  # 101's original NPC acceptance, suppressed by reservation.
    assert capture(replay)["throughput"] == chart
    with rt.engine.connect() as db:
        # Bypass the snapshot cache to verify the archive query itself.
        direct = archive_throughput(db, chart["start_at"], chart["end_at"])
        assert direct == {k: v for k, v in chart.items() if k != "period_kind"}


def test_snapshot_freezes_clock_for_all_client_and_chart_reads(replay, monkeypatch):
    post(replay, "/demo/connect", {"driver_id": "23358", "pairing_code": "123456"})
    rt = replay["app"].state.demo
    original_session = rt.session

    def delayed_session(driver):
        # Model time spent rendering each client while replay runs at x60.
        rt._last_tick -= 10
        return original_session(driver)

    monkeypatch.setattr(rt, "session", delayed_session)
    rt.running, rt.speed = True, 60
    data = capture(replay)
    rt.running = False
    at = data["simulation"]["simulated_at"]
    assert all(c["simulated_at"] == at for c in data["clients"])
    assert data["throughput"]["end_at"] == "2025-12-11 00:00:00"
    assert rt.engine.snapshot()["at"] == at
    assert rt._syncing is False


def test_nanosecond_clock_and_histogram_boundaries_are_supported(replay):
    seek(replay, "12:01:59.751999999")
    data = capture(replay)
    assert data["throughput"]["start_at"] == DAY + "00:00:00"
    assert data["orders"][0]["waiting_seconds"] == pytest.approx(119.751999999)
    assert all(d["waiting_seconds"] >= 0 for d in data["drivers"])
    with replay["app"].state.demo.engine.connect() as db:
        chart = archive_throughput(
            db, DAY + "12:01:59.751999999", DAY + "12:02:01.751999999"
        )
    assert chart["end_at"] == DAY + "12:02:01.751999999"
    assert chart["interval_seconds"] == 1
    assert chart["totals"] == {"started": 1, "completed": 0}
    assert chart["buckets"][0]["started"] == 1  # acceptance at 12:02:00
    assert chart["buckets"][1]["started"] == 0


def test_old_run_migration_preserves_clock_and_labels_unknown_start(replay):
    rt = replay["app"].state.demo
    advance(replay, 30)
    before = rt.engine.snapshot()
    with rt.store.connect() as db:
        db.execute("DELETE FROM demo_replay_run_periods WHERE run_id=?", (rt.run_id,))
    restored = CityReplay(rt.store)
    assert restored.snapshot() == before
    with restored.connect() as db:
        period = replay_period(db, rt.run_id, rt._at())
        chart = archive_throughput(db, DAY + "00:00:00", "2025-12-11 00:00:00")
    assert period["start"] == before["at"] and period["start_known"] is False
    assert chart["start_at"] == DAY + "00:00:00" and chart["start_known"] is True
    assert chart["warnings"] == []
    seek(replay, "12:05:00")
    chart = capture(replay)["throughput"]
    assert chart["start_known"] is True and chart["warnings"] == []


def test_complete_lists_exceed_500_and_chart_totals_remain_exact(tmp_path):
    source = Store(tmp_path / "source.sqlite3")
    with source.connect() as db:
        for index in range(605):
            key, driver = str(index + 1), str(index + 1000)
            db.execute(
                """INSERT INTO orders(order_id,created_ts,from_zone,to_zone,trip_distance_m,
                trip_duration_s,passenger_price,recommended_price,status,final_price,historical)
                VALUES(?,?,'1','2',1000,300,200,200,'completed',200,1)""",
                (key, DAY + "12:00:00"),
            )
            db.execute(
                "INSERT INTO bids VALUES(?,?,?,200,100,30,'feed','done',?,?,?,NULL)",
                (
                    key,
                    driver,
                    DAY + "12:19:00",
                    DAY + "12:20:00",
                    DAY + "12:30:00",
                    DAY + "12:30:00",
                ),
            )
            db.execute(
                "INSERT INTO shifts VALUES(?,?,?,?,1,200)",
                (key, driver, DAY + "11:00:00", DAY + "13:00:00"),
            )
    source.add_coverage(DAY + "00:00:00", "2025-12-11 00:00:00")
    store = Store(prepare_demo_database(source.path, tmp_path / "demo.sqlite3"))
    engine = CityReplay(store)
    engine.seek(DAY + "12:10:00")
    rt = SimpleNamespace(store=store, engine=engine)
    with engine.connect() as db:
        period = replay_period(db, engine.snapshot()["run_id"], DAY + "12:10:00")
        orders = open_orders(db, period)
        drivers = waiting_drivers(db, rt, period, [], completed_totals(db, period))
        chart = archive_throughput(db, DAY + "00:00:00", "2025-12-11 00:00:00")
    assert len(orders) == len(drivers) == 605
    assert all(r["status"] == "open" and r["waiting_seconds"] == 600 for r in orders)
    assert all(r["status"] == "available" and r["zone"] is None for r in drivers)
    assert chart["totals"] == {"started": 605, "completed": 605}
    engine.advance(DAY + "12:30:00")
    with engine.connect() as db:
        period = replay_period(db, engine.snapshot()["run_id"], DAY + "12:30:00")
        assert open_orders(db, period) == []
        drivers = waiting_drivers(db, rt, period, [], completed_totals(db, period))
        chart = archive_throughput(db, DAY + "00:00:00", "2025-12-11 00:00:00")
    assert len(drivers) == 605 and all(r["zone"] == "2" for r in drivers)
    assert all(
        r["completed_in_run"] == 1 and r["revenue_in_run"] == 200 for r in drivers
    )
    assert chart["totals"] == {"started": 605, "completed": 605}
    assert sum(b["started"] for b in chart["buckets"]) == 605
    assert chart["buckets"][-1]["cumulative_completed"] == 605


def test_csv_chart_uses_exact_half_open_event_boundaries_and_carried_in(replay):
    engine = replay["app"].state.demo.engine
    with engine.connect() as db:
        chart = archive_throughput(db, DAY + "12:02:00", DAY + "12:20:00")
        assert chart["totals"] == {"started": 1, "completed": 1}
        assert chart["carried_in"] == 0
        assert chart["buckets"][0]["started"] == 1
        incoming = archive_throughput(db, DAY + "12:10:00", DAY + "12:20:00")
        assert incoming["totals"] == {"started": 0, "completed": 1}
        assert incoming["carried_in"] == 1
        assert incoming["buckets"][0]["completed"] == 1
        following = archive_throughput(db, DAY + "12:20:00", DAY + "12:30:00")
        assert following["totals"] == {"started": 1, "completed": 0}
        assert following["carried_in"] == 0


def test_csv_chart_excludes_cancelled_and_ambiguous_winners_and_requires_success(tmp_path):
    source = Store(tmp_path / "source.sqlite3")
    next_day = "2025-12-11 "
    rows = [
        ("1", "completed", "2025-12-09 23:55:00", DAY + "00:00:00"),
        ("2", "completed", DAY + "00:00:00", DAY + "00:10:00"),
        ("3", "completed", DAY + "23:59:59.999999999", next_day + "00:00:00"),
        ("4", "completed", next_day + "00:00:00", next_day + "00:10:00"),
        ("5", "cancelled", DAY + "12:00:00", DAY + "12:10:00"),
        ("6", "accepted", DAY + "12:00:00", DAY + "12:10:00"),
        ("7", "completed", DAY + "12:00:00", DAY + "12:10:00"),
        ("8", "completed", DAY + "13:00:00", None),
    ]
    with source.connect() as db:
        for key, status, accept, done in rows:
            db.execute(
                """INSERT INTO orders(order_id,created_ts,from_zone,to_zone,trip_distance_m,
                trip_duration_s,passenger_price,recommended_price,status,final_price,historical)
                VALUES(?,'2025-12-09 23:00:00','1','2',1000,300,200,200,?,200,1)""",
                (key, status),
            )
            for driver in (["10", "11"] if key == "7" else ["10"]):
                db.execute(
                    """INSERT INTO bids VALUES(?,?,'2025-12-09 23:30:00',200,100,30,
                    'feed','done',?,?,?,NULL)""",
                    (key, driver, accept, done, done),
                )
    store = Store(prepare_demo_database(source.path, tmp_path / "demo.sqlite3"))
    engine = CityReplay(store)
    with engine.connect() as db:
        chart = archive_throughput(db, DAY + "00:00:00", next_day + "00:00:00")
        assert chart["totals"] == {"started": 4, "completed": 2}
        assert chart["carried_in"] == 1
        assert chart["buckets"][0]["started"] == 1
        assert chart["buckets"][0]["completed"] == 2
        assert chart["buckets"][-1]["started"] == 1
        following = archive_throughput(db, next_day + "00:00:00", "2025-12-12 00:00:00")
        assert following["totals"] == {"started": 1, "completed": 2}
        assert following["carried_in"] == 3


def test_csv_chart_rejects_invalid_or_empty_time_windows(replay):
    with replay["app"].state.demo.engine.connect() as db:
        for start, end in [
            (DAY + "00:00:00", DAY + "00:00:00"),
            (DAY + "12:00:00", DAY + "00:00:00"),
            ("not-a-date", DAY + "00:00:00"),
            (DAY + "00:00:00+09:00", "2025-12-11 00:00:00+09:00"),
        ]:
            with pytest.raises(DataError):
                archive_throughput(db, start, end)
