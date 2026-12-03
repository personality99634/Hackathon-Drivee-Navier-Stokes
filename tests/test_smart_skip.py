"""Skip moves the shared archive clock without shortening the active trip."""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from driver_demand.backend.city_replay import CityReplay
from driver_demand.backend.demo_api import prepare_demo_database
from driver_demand.backend.replay_runtime import ReplayRuntime
from driver_demand.backend.schemas import DriverProfile
from driver_demand.backend.smart_offers import SmartOffers
from driver_demand.backend.storage import Store
from driver_demand.data import timestamp
from test_replay_demo import DAY, advance, post, replay, seek
from test_smart_offers import begin, poll, respond


def skip(data, order_id="100"):
    return post(data, f"/demo/orders/{order_id}/skip", {})


def test_skip_stops_at_180s_preserves_duration_clock_settings_and_prompt(
    replay, monkeypatch
):
    rt = begin(replay, remaining=240)
    original = rt.active_order("23357")
    original_due = rt._due(original)
    clock = [1000.0]
    monkeypatch.setattr(
        "driver_demand.backend.smart_offers.time.monotonic", lambda: clock[0]
    )
    post(replay, "/demo/simulation", {"running": True, "speed": 60})
    before = rt._at()
    # Searching by itself cannot advance clocks or mark any offer as shown.
    target = rt.smart_offers.next_offer_at("23357", original)
    assert target == original_due - timedelta(seconds=180)
    assert rt._at() == before
    assert rt.store.rows("SELECT COUNT(*) n FROM demo_smart_offers")[0]["n"] == 0
    result = skip(replay)
    assert result["outcome"] == "smart_offer" and result["order_id"] == "100"
    assert result["simulated_at"] == DAY + "12:08:30"
    offer = result["smart_offer"]
    assert offer["remaining_seconds"] == 180 and offer["order"]["order_id"] == "101"
    assert rt.running is True and rt.speed == 60
    assert rt._due(rt.active_order("23357")) == original_due
    assert rt.active_order("23357")["trip_duration_s"] == original["trip_duration_s"]
    # Freeze simulated time, then allow real notification time to pass.
    rt.running = False
    clock[0] += 5
    again = skip(replay)
    assert again["smart_offer"]["id"] == offer["id"]
    assert again["smart_offer"]["ttl_seconds"] == 25
    assert rt.store.rows("SELECT COUNT(*) n FROM demo_smart_offers")[0]["n"] == 1


def test_skip_finds_later_creation_inside_window_without_showing_future_early(replay):
    rt = begin(replay, remaining=299, pickup_seconds=0)
    assert rt.engine.order("101") is None
    result = skip(replay)
    assert result["outcome"] == "smart_offer"
    assert result["simulated_at"] == DAY + "12:05:00"
    assert result["smart_offer"]["remaining_seconds"] == 90
    assert result["smart_offer"]["order"]["created_ts"] == DAY + "12:05:00"
    assert rt.store.rows("SELECT COUNT(*) n FROM demo_smart_offers")[0]["n"] == 1


def test_repeated_skip_keeps_valid_prompt_after_remaining_crosses_below_60(replay):
    rt = begin(replay, remaining=61)
    offer = poll(replay)["offer"]
    advance(replay, 6)
    result = skip(replay)
    assert result["outcome"] == "smart_offer"
    assert result["smart_offer"]["id"] == offer["id"]
    assert result["smart_offer"]["remaining_seconds"] == 55
    assert 0 < result["smart_offer"]["ttl_seconds"] <= offer["ttl_seconds"]
    assert rt.active_order("23357")["order_id"] == "100"


@pytest.mark.parametrize(
    "accepted_at,expected",
    [("12:01:00", "smart_offer"), ("12:00:59.500000", "completed")],
)
def test_creation_exactly_at_60_seconds_is_inclusive_but_half_second_later_is_not(
    replay, accepted_at, expected
):
    seek(replay, accepted_at)
    post(replay, "/demo/orders/100/accept", {})
    rt = replay["app"].state.demo
    due = rt._due(rt.active_order("23357"))
    result = skip(replay)
    assert result["outcome"] == expected
    if expected == "smart_offer":
        assert result["smart_offer"]["remaining_seconds"] == 60
        assert result["simulated_at"] == DAY + "12:05:00"
    else:
        assert result["smart_offer"] is None and rt._at() == due
        assert rt.engine.order("100")["replay_done_ts"] == str(due)
        assert rt.store.rows("SELECT COUNT(*) n FROM demo_smart_offers")[0]["n"] == 0


@pytest.mark.parametrize(
    "reason", ["disabled", "unprofitable", "skipped", "claimed", "late"]
)
def test_skip_finishes_when_notification_is_ineligible_without_new_dedup_rows(
    replay, reason
):
    rt = begin(replay, remaining=59 if reason == "late" else 240)
    if reason == "disabled":
        post(replay, "/demo/notifications", {"enabled": False})
    elif reason == "unprofitable":
        rt.store.update_profile(
            "23357",
            rt.store.profile("23357").model_copy(
                update={"minimum_net_per_hour": 100000}
            ),
        )
    elif reason == "skipped":
        rt = begin(replay)
        respond(replay, poll(replay)["offer"], {"action": "skip"})
    elif reason == "claimed":
        rt.engine.claim("101", "23358", pickup_km=0, pickup_seconds=0)
    due = rt._due(rt.active_order("23357"))
    seen = rt.store.rows("SELECT COUNT(*) n FROM demo_smart_offers")[0]["n"]
    result = skip(replay)
    assert result["outcome"] == "completed" and result["smart_offer"] is None
    assert rt._at() == due and rt.active_order("23357") is None
    assert rt.engine.order("100")["replay_done_ts"] == str(due)
    assert rt.store.rows("SELECT COUNT(*) n FROM demo_smart_offers")[0]["n"] == seen
    assert replay["client"].get("/demo/income").json()["completed_rides"] == 1


def test_skip_with_reserved_next_order_finishes_only_current_and_starts_queue(replay):
    rt = begin(replay)
    respond(replay, poll(replay)["offer"], {"action": "accept"})
    due = rt._due(rt.active_order("23357"))
    result = skip(replay)
    assert result["outcome"] == "completed" and result["order_id"] == "100"
    assert rt._at() == due
    assert rt.active_order("23357")["order_id"] == "101"
    assert rt.active_order("23357")["claimed_ts"] == str(due)
    assert rt._state("23357")["status"] == "on_trip"


def test_skip_rejects_other_driver_stale_order_and_out_of_bounds_without_mutation(
    replay,
):
    rt = begin(replay, remaining=240)
    other = post(
        replay, "/demo/connect", {"driver_id": "23358", "pairing_code": "123456"}
    )
    original = rt.engine.snapshot()
    response = replay["client"].post(
        "/demo/orders/100/skip",
        headers={"Authorization": "Bearer " + other["access_token"]},
    )
    assert response.status_code == 409
    assert replay["client"].post("/demo/orders/101/skip").status_code == 409
    assert rt.engine.snapshot() == original
    rt.bounds["end"] = str(rt._due(rt.active_order("23357")) - timedelta(seconds=1))
    assert replay["client"].post("/demo/orders/100/skip").status_code == 409
    assert rt.engine.snapshot() == original
    assert rt.store.rows("SELECT COUNT(*) n FROM demo_smart_offers")[0]["n"] == 0


def test_search_accounts_for_pickup_history_change_without_future_leak_or_dedup(
    tmp_path,
):
    source = Store(tmp_path / "source.sqlite3")
    with source.connect() as db:
        for (
            key,
            origin,
            destination,
            created,
            accepted,
            done,
            fare,
            metres,
            seconds,
        ) in [
            ("1", "2", "1", "11:40:00", "11:50:00", "11:59:00", 200, 10000, 1200),
            ("2", "2", "1", "11:40:00", "11:50:00", "12:08:30", 200, 0, 0),
            ("50", "2", "1", "11:55:00", "12:20:00", "12:25:00", 1000, 0, 0),
            ("60", "1", "2", "11:55:00", "12:01:00", "12:30:00", 200, 0, 0),
        ]:
            db.execute(
                """INSERT INTO orders(order_id,created_ts,from_zone,to_zone,
                trip_distance_m,trip_duration_s,passenger_price,recommended_price,status,historical)
                VALUES(?,?,?,?,1000,600,?,?,'completed',1)""",
                (key, DAY + created, origin, destination, fare, fare),
            )
            db.execute(
                "INSERT INTO bids VALUES(?,?,?, ?,?,?,'feed','done',?,?,?,NULL)",
                (
                    key,
                    "7",
                    DAY + accepted,
                    fare,
                    metres,
                    seconds,
                    DAY + accepted,
                    DAY + done,
                    DAY + done,
                ),
            )
    source.add_coverage(DAY + "00:00:00", "2025-12-11 00:00:00")
    store = Store(prepare_demo_database(source.path, tmp_path / "demo.sqlite3"))
    store.create_driver("23357", DriverProfile(minimum_net_per_hour=2000))
    engine = CityReplay(store)
    engine.seek(DAY + "12:00:00")
    current = engine.claim("60", "23357", pickup_km=0, pickup_seconds=0)
    rt = SimpleNamespace(
        store=store,
        engine=engine,
        run_id=engine.snapshot()["run_id"],
        _at=lambda: timestamp(engine.snapshot()["at"]),
        _due=ReplayRuntime._due,
        _state=lambda _: {"zone": "1"},
        active_order=lambda _: current,
    )
    rt._card = lambda *args, **kwargs: ReplayRuntime._card(rt, *args, **kwargs)
    offers = SmartOffers(rt)
    assert offers.next_offer_at("23357", current) == timestamp(DAY + "12:08:30")
    assert rt._at() == timestamp(DAY + "12:00:00")
    assert offers.pending == {}
    assert store.rows("SELECT COUNT(*) n FROM demo_smart_offers")[0]["n"] == 0
