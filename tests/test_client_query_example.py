"""The saved request example must explain the same gross ranking as the API."""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from examples.run_client_query import revenue_calculations


@pytest.mark.parametrize("legacy_cost", [0, 1000])
def test_example_keeps_relocation_time_and_ignores_legacy_expenses(legacy_cost):
    at = pd.Timestamp("2025-12-21 01:00:00")
    slots = pd.date_range(at, periods=8, freq="15min")
    profile = SimpleNamespace(commission_fraction=0.99, cost_per_km=legacy_cost)
    forecast = {"slots": slots, "zones": ["1", "2"]}
    # Arrival at 01:10 selects the four slots beginning at 01:15.
    rates = np.array([[9999, 9999], [200, 300], [200, 500], [200, 700],
                      [200, 900], [200, 9999], [200, 9999], [200, 9999]])
    engine = SimpleNamespace(
        city=SimpleNamespace(forecast=lambda *args: forecast),
        store=SimpleNamespace(profile=lambda driver: profile),
        market_rates=lambda *args: rates,
        distance=lambda *args: (5, 10),
    )
    result = {"alternatives": [{"zone": "2", "estimated_revenue_next_hour": 500}]}

    saved = revenue_calculations(engine, "7", "1", at, result)

    assert len(saved) == 1
    row = saved[0]
    assert row["score_unrounded"] == 500
    assert row["estimated_revenue_per_hour_unrounded"] == 600
    assert row["working_minutes_after_move"] == 50
    assert row["forecast_window_start"] == "2025-12-21 01:15:00"
    assert row["forecast_window_end_exclusive"] == "2025-12-21 02:15:00"
    assert row["income_basis"] == "gross_revenue"
    assert not any("cost" in key or "commission" in key for key in row)


def test_example_rejects_response_with_old_deducted_score():
    at = pd.Timestamp("2025-12-21 01:00:00")
    forecast = {"slots": pd.date_range(at, periods=8, freq="15min"), "zones": ["2"]}
    engine = SimpleNamespace(
        city=SimpleNamespace(forecast=lambda *args: forecast),
        store=SimpleNamespace(profile=lambda driver: SimpleNamespace(cost_per_km=8)),
        market_rates=lambda *args: np.full((8, 1), 600.0),
        distance=lambda *args: (5, 10),
    )
    old_result = {"alternatives": [{"zone": "2", "estimated_revenue_next_hour": 460}]}
    with pytest.raises(AssertionError):
        revenue_calculations(engine, "7", "1", at, old_result)
