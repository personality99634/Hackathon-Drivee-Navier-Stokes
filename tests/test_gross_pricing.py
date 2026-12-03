"""Revenue calculations must ignore costs stored by older installations."""

from types import SimpleNamespace

import pytest
import torch

from driver_demand.backend.archive_replay import select_examples
from driver_demand.backend.pricing import PriceAdvisor
from driver_demand.backend.schemas import DriverProfile, OrderInput, OrderStatus
from driver_demand.backend.storage import Store, dumps


def order_row(order_id="1", price=300, duration_s=1200):
    return {
        "order_id": order_id,
        "created_ts": "2025-12-21 01:00:00",
        "from_zone": "1",
        "to_zone": "2",
        "trip_distance_m": 8000,
        "trip_duration_s": duration_s,
        "passenger_price": price,
        "recommended_price": price,
        "passenger_id": None,
    }


def advisor_without_weights():
    advisor = object.__new__(PriceAdvisor)
    advisor.replay_retrospective = False
    advisor.mapping = {"1": 0, "2": 1}
    advisor.artifact = {
        "available_from": "2025-12-20 00:00:00",
        "ratio_limits": [0.8, 1.5],
        "mean": torch.zeros(13),
        "std": torch.ones(13),
        "temperature": 1,
        "completion_given_acceptance": 0.8,
    }
    # Constant probability isolates economics from model quality and weights.
    advisor.model = lambda x, z: torch.zeros(len(x))
    return advisor


@pytest.mark.parametrize("commission,cost", [(0, 0), (0.15, 8), (0.99, 1000)])
def test_price_recommendation_uses_revenue_not_legacy_costs(commission, cost):
    advisor = advisor_without_weights()
    free = DriverProfile(
        commission_fraction=0, cost_per_km=0, minimum_net_per_hour=600
    )
    legacy = free.model_copy(
        update={"commission_fraction": commission, "cost_per_km": cost}
    )
    arguments = (3, 10, "2025-12-21 01:05:00")
    expected = advisor.quote(order_row(), free, *arguments)
    actual = advisor.quote(order_row(), legacy, *arguments)

    assert actual == expected
    assert actual["minimum_economic_price"] == 300  # 600 rub/hour, 30 minutes.
    assert actual["recommended_price"] == 450
    assert actual["income_basis"] == "gross_revenue"
    for choice in actual["alternatives"]:
        assert choice["revenue_if_completed"] == choice["price"]
        assert choice["net_if_completed"] == choice["revenue_if_completed"]
        assert choice["expected_revenue_per_attempt"] == pytest.approx(
            choice["price"] * 0.5 * 0.8
        )
        assert choice["expected_net_per_attempt"] == choice[
            "expected_revenue_per_attempt"
        ]
        assert choice["meets_income_floor"] == (choice["price"] >= 300)


def test_revenue_threshold_still_rejects_prices_below_hourly_goal():
    quote = advisor_without_weights().quote(
        order_row(), DriverProfile(minimum_net_per_hour=1200),
        3, 10, "2025-12-21 01:05:00",
    )
    assert quote["minimum_economic_price"] == 600
    assert quote["recommended_price"] is None
    assert not any(choice["meets_income_floor"] for choice in quote["alternatives"])


@pytest.mark.parametrize("commission,cost", [(0, 0), (0.15, 8), (0.99, 1000)])
def test_archive_selection_compares_gross_hourly_revenue(commission, cost):
    assistant = SimpleNamespace(
        distance=lambda origin, zone, profile: (1, 0),
        pricing=SimpleNamespace(
            quote=lambda row, *args: {"recommended_price": row["passenger_price"]}
        ),
    )
    rows = [order_row("1", 100, 3600), order_row("2", 600, 3600)]
    profile = DriverProfile(
        commission_fraction=commission, cost_per_km=cost, minimum_net_per_hour=350
    )
    selected = select_examples(
        rows, assistant, profile, "1", "2025-12-21 01:05:00", count=1
    )
    assert [row["order_id"] for row in selected] == ["2"]


@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize("pickup_km", [None, 4])
def test_completed_trip_persists_actual_fare_without_deductions(
    tmp_path, registered, pickup_km
):
    store = Store(tmp_path / "city.sqlite3")
    if registered:
        # Simulate the JSON profile already persisted by an old installation.
        with store.connect() as db:
            db.execute(
                "INSERT INTO drivers VALUES(?,?)",
                ("7", dumps({"commission_fraction": 0.99, "cost_per_km": 1000})),
            )
    store.add_order(OrderInput(
        **order_row(), expires_ts="2025-12-21 02:00:00"
    ))
    event = OrderStatus(
        event_id="complete-1", at="2025-12-21 01:30:00", status="completed",
        driver_id="7", final_price=430, pickup_km=pickup_km,
    )
    assert store.update_order("1", event)
    assert not store.update_order("1", event)
    trips = store.rows("SELECT * FROM trips")
    assert len(trips) == 1
    assert trips[0]["fare"] == 430
    assert trips[0]["net_at_completion"] == 430
    assert trips[0]["pickup_km"] == pickup_km
