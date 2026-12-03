from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
import json
import time

import numpy as np
import pandas as pd
import pytest
import torch
from fastapi.testclient import TestClient

from driver_demand.backend.api import create_backend
from driver_demand.backend.city_model import CityNetwork, context_at, training_arrays
from driver_demand.backend.pricing import BidNetwork
from driver_demand.backend.schemas import (
    DriverProfile,
    DriverState,
    OrderInput,
    OrderStatus,
    BidInput,
    AssistantQuery,
)
from driver_demand.backend.storage import Store
from driver_demand.data import DataError, DemandPanel

AT = pd.Timestamp("2026-01-01 10:05:00")
ADMIN = "service-test-key-with-32-characters"


class FixtureRouter:
    """Isolate API integration from downloaded weights; encoder has separate tests."""

    def route(self, text):
        known = {
            "Где ждать заказы?": "waiting_zone",
            "где выгодный район поблизости?": "waiting_zone",
            "Покажи выгодные заказы в районе": "orders",
            "Помоги с ценой": "bid",
            "После этой поездки куда?": "after_dropoff",
        }
        action = known.get(text)
        return {
            "status": "matched" if action else "out_of_scope",
            "action": action,
            "candidates": (
                [{"action": action, "label": "Тестовая функция", "score": 0.9}]
                if action
                else []
            ),
        }


@pytest.fixture
def backend(tmp_path):
    models = tmp_path / "models"
    models.mkdir()
    store = Store(tmp_path / "city.sqlite3")
    with store.connect() as db:
        db.executemany(
            "INSERT INTO distances VALUES(?,?,?)",
            [("1", "1", 0), ("2", "2", 0), ("1", "2", 1), ("2", "1", 1)],
        )
    store.set_metadata("zones", ["1", "2"])
    store.add_coverage("2025-12-25 00:00:00", "2026-01-01 10:00:00")
    city = CityNetwork(2)
    with torch.no_grad():
        for p in city.parameters():
            p.zero_()
        city.layers[-1].bias.fill_(np.log(10))
    economics = {
        "1": {
            "fare": 300.0,
            "distance_km": 1.0,
            "trip_minutes": 10.0,
            "competition_by_hour": [2.0] * 24,
        },
        "2": {
            "fare": 700.0,
            "distance_km": 10.0,
            "trip_minutes": 15.0,
            "competition_by_hour": [2.0] * 24,
        },
    }
    torch.save(
        {
            "version": 1,
            "state_dict": city.state_dict(),
            "zones": ["1", "2"],
            "baseline": torch.ones(2, 7, 24),
            "train_end": "2025-12-20 00:00:00",
            "validation_end": "2025-12-22 00:00:00",
            "data_end": "2025-12-24 00:00:00",
            "economics": economics,
        },
        models / "city.pt",
    )
    pricing = BidNetwork(2)
    with torch.no_grad():
        for p in pricing.parameters():
            p.zero_()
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
            "available_from": "2025-12-24 00:00:00",
            "passenger_history_trained": False,
        },
        models / "pricing.pt",
    )
    tokens = {
        "11": store.create_driver(
            "11",
            DriverProfile(cost_per_km=1, commission_fraction=0.1, costs_confirmed=True),
        ),
        "12": store.create_driver(
            "12",
            DriverProfile(
                cost_per_km=100, commission_fraction=0.1, costs_confirmed=True
            ),
        ),
    }
    for driver in tokens:
        store.add_state(
            driver,
            DriverState(
                event_id="initial-" + driver,
                at="2026-01-01 10:00:00",
                zone="1",
                status="available",
            ),
        )
    app = create_backend(
        store.path, models, ADMIN, worker_interval=0, intent_router=FixtureRouter()
    )
    app.state.assistant.now = lambda: AT
    return store, app.state.assistant, TestClient(app), tokens


def order(order_id="100", **overrides):
    return OrderInput(
        **{
            "order_id": order_id,
            "created_ts": "2026-01-01 10:01:00",
            "from_zone": "1",
            "to_zone": "2",
            "trip_distance_m": 3000,
            "trip_duration_s": 600,
            "passenger_price": 600,
            "recommended_price": 600,
            "expires_ts": "2026-01-01 10:20:00",
            "passenger_id": "passenger-A",
            **overrides,
        }
    )


def auth(tokens, driver="11"):
    return {"Authorization": "Bearer " + tokens[driver]}


def test_durable_orders_idempotency_and_conflict(backend):
    store, _, _, _ = backend
    assert store.add_order(order())
    assert not store.add_order(order())
    with pytest.raises(DataError):
        store.add_order(order(passenger_price=999))
    reopened = Store(store.path)
    assert reopened.rows("SELECT COUNT(*) AS n FROM orders")[0]["n"] == 1
    assert reopened.rows("SELECT COUNT(*) AS n FROM jobs")[0]["n"] == 1
    assert reopened.rows("SELECT COUNT(*) AS n FROM event_log")[0]["n"] >= 1


def test_authentication_and_driver_isolation(backend):
    store, assistant, client, tokens = backend
    assert client.get("/me/profile").status_code == 401
    assert (
        client.post(
            "/events/orders", json=order().model_dump(), headers=auth(tokens)
        ).status_code
        == 401
    )
    assert (
        client.get("/me/profile", headers=auth(tokens, "12")).json()["driver_id"]
        == "12"
    )
    response = client.post(
        "/me/state",
        headers=auth(tokens),
        json={
            "event_id": "spoof",
            "at": str(AT),
            "zone": "1",
            "status": "available",
            "driver_id": "12",
        },
    )
    assert response.status_code == 422
    request = {"action": "waiting_zone", "as_of": str(AT)}
    result = client.post("/me/assistant", headers=auth(tokens), json=request)
    assert result.status_code == 200, result.text
    key = result.json()["recommendation_id"]
    assert (
        client.post(
            f"/me/recommendations/{key}/feedback",
            headers=auth(tokens, "12"),
            json={"decision": "accepted"},
        ).status_code
        == 422
    )


def test_legacy_costs_do_not_change_zone_recommendation(backend):
    store, assistant, _, _ = backend
    # Existing databases may still contain previously saved expense settings.
    with store.connect() as db:
        for driver, commission, km_cost in (("11", 0.1, 1), ("12", 0.9, 1000)):
            profile = store.profile(driver).model_dump()
            profile.update(commission_fraction=commission, cost_per_km=km_cost, costs_confirmed=True)
            db.execute("UPDATE drivers SET profile=? WHERE driver_id=?", (json.dumps(profile), driver))
    a = assistant.zone_ranking("11", AT)
    b = assistant.zone_ranking("12", AT)
    assert a["recommended_zone"] == "2"
    assert b["recommended_zone"] == "2"
    assert a["alternatives"] == b["alternatives"]
    assert len(a["alternatives"]) == 2
    assert a["speech_text"] == f"Район 2, {round(a['alternatives'][0]['estimated_revenue_next_hour'])} рублей в час"
    assert a["income_basis"] == "gross_revenue"


def test_after_dropoff_uses_destination_without_future_observations(backend):
    _, assistant, _, _ = backend
    result = assistant.answer(
        "11",
        AssistantQuery(
            action="after_dropoff",
            as_of=str(AT),
            dropoff_zone="2",
            dropoff_ts="2026-01-01 10:30:00",
        ),
    )
    assert result["from_zone"] == "2"
    assert result["available_from"] == "2026-01-01 10:30:00"
    assert result["as_of"] == str(AT)


def test_shift_plan_contains_breaks_and_finish(backend):
    _, assistant, _, _ = backend
    result = assistant.shift_plan("11", AT)
    assert result["active_hours"] == 8
    assert len(result["breaks"]) == 1
    assert pd.Timestamp(result["suggested_finish"]) - pd.Timestamp(
        result["suggested_start"]
    ) == pd.Timedelta(hours=8.5)
    assert result["estimated_net"] > 0


def test_shift_speech_uses_actual_clock_and_break_plan(backend, monkeypatch):
    store, assistant, _, _ = backend
    at = pd.Timestamp("2026-01-01 05:00:00")
    store.add_state("11", DriverState(event_id="shift-start", at=str(at), zone="1", status="available"))
    profile = store.profile("11").model_copy(update={"planned_shift_hours": 7.5})
    store.update_profile("11", profile)
    forecast = {"zones": ["1"], "slots": pd.date_range("2026-01-01 06:00:00", periods=96, freq="15min"), "warnings": []}
    monkeypatch.setattr(assistant.city, "forecast", lambda *_: forecast)
    rates = np.zeros((96, 1))
    rates[:32] = 1000
    monkeypatch.setattr(assistant, "market_rates", lambda *_: rates)
    result = assistant.shift_plan("11", at)
    assert result["suggested_start"] == "2026-01-01 06:00:00"
    assert result["suggested_finish"] == "2026-01-01 14:00:00"
    assert len(result["breaks"]) == 1
    assert result["speech_text"] == "С 6 утра до 2 дня с одним перерывом"
    assert result["estimated_revenue"] == 7500


@pytest.mark.parametrize("minutes,decision,speech", [
    (300, "take_break", "Да, вы работаете уже 5 часов"),
    (60, "continue", "Нет, сейчас можно продолжать"),
    (600, "finish_shift", "Пора закончить смену: вы работаете уже 10 часов"),
])
def test_break_speech_matches_actual_activity(backend, monkeypatch, minutes, decision, speech):
    store, assistant, _, _ = backend
    monkeypatch.setattr(store, "activity", lambda *_: {"active_minutes": minutes, "continuous_active_minutes": minutes})
    # The assistant owns another Store object pointing at the same database.
    monkeypatch.setattr(assistant.store, "activity", lambda *_: {"active_minutes": minutes, "continuous_active_minutes": minutes})
    result = assistant.break_advice("11", AT)
    assert result["decision"] == decision
    assert result["speech_text"] == speech


def test_old_profile_expenses_are_accepted_but_not_exposed():
    profile = DriverProfile(commission_fraction=0.8, cost_per_km=999, costs_confirmed=True)
    assert not {"commission_fraction", "cost_per_km", "costs_confirmed"} & profile.model_dump().keys()


def test_break_due_even_in_profitable_area_and_after_dropoff(backend):
    store, assistant, _, _ = backend
    store.add_state(
        "11",
        DriverState(
            event_id="early", at="2026-01-01 05:00:00", zone="1", status="available"
        ),
    )
    store.add_state(
        "11",
        DriverState(
            event_id="trip", at="2026-01-01 10:03:00", zone="1", status="on_trip"
        ),
    )
    result = assistant.break_advice("11", AT)
    assert result["decision"] == "take_break"
    assert result["timing"] == "after_dropoff"
    assert assistant.profitable_orders("11", AT)["orders"] == []


def test_repeated_heartbeats_do_not_prevent_rest_reset(backend):
    store, _, _, _ = backend
    for event, at, status in [
        ("a", "2026-01-01 05:00:00", "available"),
        ("b", "2026-01-01 09:00:00", "break"),
        ("c", "2026-01-01 09:10:00", "break"),
        ("d", "2026-01-01 09:20:00", "break"),
        ("e", "2026-01-01 09:30:00", "available"),
    ]:
        store.add_state(
            "11", DriverState(event_id=event, at=at, zone="1", status=status)
        )
    assert store.activity("11", AT)["continuous_active_minutes"] == 35


def test_notifications_are_deduplicated_scoped_and_expire(backend):
    store, assistant, client, tokens = backend
    p = store.profile("12")
    p.notifications_enabled = False
    store.update_profile("12", p)
    store.add_order(order())
    assert assistant.process_notifications(AT) == 1
    first = client.get("/me/notifications", headers=auth(tokens)).json()[
        "notifications"
    ]
    assert len(first) == 1
    assert (
        client.get("/me/notifications", headers=auth(tokens, "12")).json()[
            "notifications"
        ]
        == []
    )
    store.add_state(
        "11",
        DriverState(
            event_id="refresh", at="2026-01-01 10:04:00", zone="1", status="available"
        ),
    )
    assistant.process_notifications(AT)
    assert len(assistant.notifications("11", AT)) == 1
    key = first[0]["id"]
    assert (
        client.post(
            f"/me/notifications/{key}/ack", headers=auth(tokens, "12")
        ).status_code
        == 404
    )
    assert (
        client.post(f"/me/notifications/{key}/ack", headers=auth(tokens)).status_code
        == 200
    )
    assert assistant.notifications("11", "2026-01-01 10:21:00") == []
    store.update_order(
        "100",
        OrderStatus(
            event_id="accepted",
            at="2026-01-01 10:05:00",
            status="accepted",
            driver_id="11",
        ),
    )
    assert assistant.notifications("11", AT) == []


def test_break_due_suppresses_order_notifications(backend):
    store, assistant, _, _ = backend
    store.add_state(
        "11",
        DriverState(
            event_id="long-shift",
            at="2026-01-01 05:00:00",
            zone="1",
            status="available",
        ),
    )
    store.add_order(order())
    assistant.process_notifications(AT)
    assert assistant.notifications("11", AT) == []


def test_passenger_cold_start_then_history_and_future_filter(backend):
    store, assistant, _, _ = backend
    store.add_order(order())
    initial = assistant.order_quote("11", "100", AT)
    assert initial["passenger_context"]["mode"] == "cold_start"
    for i in range(9):
        oid = str(200 + i)
        store.add_order(order(oid, created_ts="2026-01-01 08:00:00"))
        future = i == 8
        store.add_bid(
            BidInput(
                event_id="bid-" + oid,
                order_id=oid,
                driver_id="12",
                bid_ts="2026-01-01 08:01:00",
                bid_price=600,
                pickup_m=1000,
                pickup_s=120,
                outcome="done",
                accept_ts="2026-01-01 08:02:00",
                done_ts="2026-01-01 11:00:00" if future else "2026-01-01 08:20:00",
                resolved_ts="2026-01-01 11:00:00" if future else "2026-01-01 08:20:00",
            )
        )
    personal = assistant.order_quote("11", "100", AT)
    assert personal["passenger_context"]["mode"] == "personalized_calibration"
    assert personal["passenger_context"]["resolved_bids"] == 8
    assert (
        personal["recommended"]["acceptance_probability"]
        > initial["recommended"]["acceptance_probability"]
    )
    assert "passenger_id" not in personal


def test_no_bid_below_economic_floor(backend):
    store, assistant, _, _ = backend
    profile = store.profile("11")
    profile.minimum_net_per_hour = 100000
    store.update_profile("11", profile)
    store.add_order(order())
    result = assistant.order_quote("11", "100", AT)
    assert result["recommended_price"] is None
    assert not any(r["meets_income_floor"] for r in result["alternatives"])


def test_completed_ride_is_idempotent_and_owner_checked(backend):
    store, assistant, _, _ = backend
    store.add_order(order(created_ts="2026-01-01 09:00:00"))
    store.update_order(
        "100",
        OrderStatus(
            event_id="a", at="2026-01-01 09:01:00", status="accepted", driver_id="11"
        ),
    )
    with pytest.raises(DataError):
        store.update_order(
            "100",
            OrderStatus(
                event_id="wrong",
                at="2026-01-01 09:10:00",
                status="completed",
                driver_id="12",
                final_price=600,
            ),
        )
    done = OrderStatus(
        event_id="done",
        at="2026-01-01 09:10:00",
        status="completed",
        driver_id="11",
        final_price=600,
        pickup_km=1,
    )
    assert store.update_order("100", done)
    assert not store.update_order("100", done)
    result = assistant.daily_report("11", "2026-01-01", AT)
    assert result["gross_revenue"] == 600
    assert result["completed_rides"] == 1
    assert result["income_basis"] == "gross_revenue"
    assert result["speech_text"] == "Вы сделали 1 заказ, заработали 600 рублей"
    assert result["actual_causal_uplift"] is None


def test_revenue_is_known_without_pickup_and_ignores_old_net_snapshot(backend):
    store, assistant, _, _ = backend
    store.add_order(order(created_ts="2026-01-01 09:00:00"))
    store.update_order(
        "100",
        OrderStatus(
            event_id="done",
            at="2026-01-01 09:10:00",
            status="completed",
            driver_id="11",
            final_price=600,
        ),
    )
    with store.connect() as db:
        db.execute("UPDATE trips SET net_at_completion=1 WHERE order_id='100'")
    result = assistant.daily_report("11", "2026-01-01", AT)
    assert result["gross_revenue"] == 600
    assert result["speech_text"] == "Вы сделали 1 заказ, заработали 600 рублей"
    assert "estimated_net_after_configured_costs" not in result
    assert "trips_with_unknown_pickup_cost" not in result


def test_repeated_recommendations_cannot_inflate_daily_opportunity(backend):
    _, assistant, _, _ = backend
    assistant.zone_ranking("11", AT)
    assistant.zone_ranking("11", AT + pd.Timedelta(minutes=5))
    result = assistant.daily_report("11", "2026-01-01", "2026-01-01 12:00:00")
    assert result["recommendations_delivered"] == 2
    assert result["non_overlapping_scenarios"] == 1
    assert result["modeled_extra_opportunity_vs_staying"] > 0
    assert result["actual_causal_uplift"] is None


def test_old_net_scenarios_neither_inflate_nor_block_new_revenue_scenarios(backend):
    store, assistant, _, _ = backend
    store.log_recommendation("11", "2026-01-01 10:00:00", "2026-01-01 11:00:00", "waiting_zone", {"costs_confirmed": True}, 999999, 0)
    store.log_recommendation("11", "2026-01-01 10:30:00", "2026-01-01 11:30:00", "waiting_zone", {"income_basis": "gross_revenue"}, 700, 500)
    result = assistant.daily_report("11", "2026-01-01", "2026-01-01 12:00:00")
    assert result["recommendations_delivered"] == 2
    assert result["non_overlapping_scenarios"] == 1
    assert result["modeled_extra_opportunity_vs_staying"] == 200


def test_city_history_requires_coverage_and_ignores_future(backend):
    store, assistant, _, _ = backend
    before, fresh, _ = assistant.city.history(AT)
    assert fresh
    store.add_order(order(created_ts="2026-01-01 10:10:00"))
    after, _, _ = assistant.city.history(AT)
    np.testing.assert_equal(before, after)
    _, fresh_later, _ = assistant.city.history("2026-01-01 11:00:00")
    assert not fresh_later


def test_city_model_cache_invalidates_on_late_order(backend):
    store, assistant, _, _ = backend
    assistant.city.forecast(AT)
    previous = list(assistant.city._cache)[0]
    store.add_order(order(created_ts="2026-01-01 09:59:00"))
    assistant.city.forecast(AT)
    assert list(assistant.city._cache)[0] != previous


def test_city_training_targets_stay_in_partition():
    slots = pd.date_range("2026-01-01", periods=120, freq="15min")
    panel = DemandPanel(slots, ["1"], np.arange(120, dtype=np.float32)[:, None])
    batch = training_arrays(panel, 10, 80)
    assert np.all(batch["t"] + batch["h"] < 80)
    assert batch["y"].max() == 79
    before = context_at(panel.counts, 20)
    panel.counts[20:] = 999999
    np.testing.assert_equal(before, context_at(panel.counts, 20))


def test_api_all_seven_actions(backend):
    store, _, client, tokens = backend
    store.add_order(order())
    requests = [
        {"action": "shift_plan"},
        {"action": "waiting_zone"},
        {"action": "orders"},
        {"action": "bid", "order_id": "100"},
        {
            "action": "after_dropoff",
            "dropoff_zone": "2",
            "dropoff_ts": "2026-01-01 10:30:00",
        },
        {"action": "break"},
        {"action": "daily_report", "date": "2026-01-01"},
    ]
    for request in requests:
        response = client.post(
            "/me/assistant", headers=auth(tokens), json={"as_of": str(AT), **request}
        )
        assert response.status_code == 200, response.text
        assert response.json()["speech_text"]
        assert response.json()["action"] == request["action"]
    unknown = client.post(
        "/me/assistant",
        headers=auth(tokens),
        json={"text": "абракадабра", "as_of": str(AT)},
    )
    assert unknown.status_code == 200
    assert unknown.json()["action"] == "clarify"
    assert unknown.json()["routing"]["status"] == "out_of_scope"


def test_concurrent_event_retries_insert_once(backend):
    store, _, _, _ = backend
    with ThreadPoolExecutor(max_workers=8) as pool:
        inserted = list(pool.map(lambda _: store.add_order(order()), range(16)))
    assert sum(inserted) == 1
    assert len(store.rows("SELECT * FROM jobs")) == 1


def test_confirmed_live_slots_are_available_for_retraining(backend):
    store, _, _, _ = backend
    store.add_order(order())
    store.add_coverage("2026-01-01 10:00:00", "2026-01-01 10:15:00")
    assert store.rows(
        "SELECT zone,orders FROM zone_slots WHERE slot_start='2026-01-01 10:00:00' ORDER BY zone"
    ) == [{"zone": "1", "orders": 1}, {"zone": "2", "orders": 0}]
    store.add_order(order("101"))
    assert (
        store.rows(
            "SELECT orders FROM zone_slots WHERE slot_start='2026-01-01 10:00:00' AND zone='1'"
        )[0]["orders"]
        == 2
    )
    store.add_coverage("2026-01-01 10:00:00", "2026-01-01 10:15:00")
    assert (
        store.rows(
            "SELECT orders FROM zone_slots WHERE slot_start='2026-01-01 10:00:00' AND zone='1'"
        )[0]["orders"]
        == 2
    )


def test_background_worker_recovers_pending_work_on_restart(backend):
    store, _, client, tokens = backend
    store.add_order(order())
    with store.connect() as db:
        db.execute("UPDATE jobs SET state='processing'")
    app = create_backend(
        store.path, store.path.parent / "models", ADMIN, worker_interval=0.03,
        voice_warmup=False,
    )
    app.state.assistant.now = lambda: AT
    with TestClient(app) as running:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = running.get("/me/notifications", headers=auth(tokens)).json()[
                "notifications"
            ]
            if result:
                break
            time.sleep(0.03)
        assert len(result) == 1


def test_shared_forecast_has_full_grid_and_requires_auth(backend):
    _, _, client, tokens = backend
    assert client.get("/me/forecast").status_code == 401
    result = client.get(
        "/me/forecast", params={"as_of": str(AT), "steps": 4}, headers=auth(tokens)
    )
    assert result.status_code == 200
    assert len(result.json()["forecasts"]) == 4
    assert all(len(row["zones"]) == 2 for row in result.json()["forecasts"])


def test_zero_passenger_offer_does_not_crash_price_search(backend):
    store, assistant, _, _ = backend
    store.add_order(order(passenger_price=0))
    result = assistant.order_quote("11", "100", AT)
    assert result["recommended_price"] is None
    assert result["alternatives"]


def test_default_text_requests_waiting_zone(backend):
    _, _, client, tokens = backend
    response = client.post(
        "/me/assistant",
        headers=auth(tokens),
        json={"text": "Где ждать заказы?", "as_of": str(AT)},
    )
    assert response.status_code == 200
    assert response.json()["action"] == "waiting_zone"


def test_profitable_nearby_zone_text_is_not_an_order_search(backend):
    _, _, client, tokens = backend
    response = client.post(
        "/me/assistant",
        headers=auth(tokens),
        json={"text": "где выгодный район поблизости?", "as_of": str(AT)},
    )
    assert response.status_code == 200
    assert response.json()["action"] == "waiting_zone"
    assert response.json()["search_limits"]["max_travel_minutes"] == 15
    assert all(row["travel_minutes"] <= 15 for row in response.json()["alternatives"])


def test_nearby_travel_limit_changes_the_recommendation(backend):
    _, _, client, tokens = backend
    response = client.post(
        "/me/assistant",
        headers=auth(tokens),
        json={
            "text": "где выгодный район поблизости?",
            "as_of": str(AT),
            "max_travel_minutes": 1,
        },
    )
    assert response.status_code == 200
    assert response.json()["recommended_zone"] == "1"
    assert len(response.json()["alternatives"]) == 1


def test_explicit_order_search_with_zone_word_still_selects_orders(backend):
    store, _, client, tokens = backend
    store.add_order(order())
    response = client.post(
        "/me/assistant",
        headers=auth(tokens),
        json={"text": "Покажи выгодные заказы в районе", "as_of": str(AT)},
    )
    assert response.status_code == 200
    assert response.json()["action"] == "orders"


def test_missing_voice_context_clarifies_without_logging_recommendation(backend):
    store, assistant, _, _ = backend
    store.add_order(order())
    for phrase, action in [
        ("Помоги с ценой", "bid"),
        ("После этой поездки куда?", "after_dropoff"),
    ]:
        result = assistant.answer("11", AssistantQuery(text=phrase, as_of=str(AT)))
        assert result["action"] == "clarify"
        assert result["routing"]["status"] == "missing_context"
        assert result["routing"]["action"] == action
    assert store.rows("SELECT COUNT(*) n FROM recommendations")[0]["n"] == 0


def test_unavailable_semantic_model_does_not_block_explicit_functions(backend):
    from driver_demand.backend.embedding import EmbeddingUnavailable

    class BrokenRouter:
        def route(self, text):
            raise EmbeddingUnavailable("missing")

    _, assistant, _, _ = backend
    assistant.intent_router = BrokenRouter()
    assert (
        assistant.answer("11", AssistantQuery())["routing"]["status"] == "unavailable"
    )
    assert (
        assistant.answer("11", AssistantQuery(action="waiting_zone"))["action"]
        == "waiting_zone"
    )


def test_speak_displayed_result_without_recalculating(backend, monkeypatch):
    store, assistant, client, tokens = backend
    spoken = []

    def synthesize(text, path):
        spoken.append(text)
        path.write_bytes(b"RIFF-test-wave")
        return path

    monkeypatch.setattr("driver_demand.backend.api.synthesize", synthesize)
    assert client.post("/me/speech", json={"text": "Привет"}).status_code == 401
    result = assistant.answer(
        "11", AssistantQuery(action="waiting_zone", as_of=str(AT))
    )
    before = store.rows("SELECT COUNT(*) n FROM recommendations")[0]["n"]
    response = client.post(
        "/me/speech", headers=auth(tokens), json={"text": result["speech_text"]}
    )
    assert (
        response.status_code == 200 and response.headers["content-type"] == "audio/wav"
    )
    assert spoken == [result["speech_text"]]
    assert store.rows("SELECT COUNT(*) n FROM recommendations")[0]["n"] == before
