import json

import numpy as np
import pandas as pd
import pytest
import torch

from driver_demand.backend.profitability import (
    FEATURE_NAMES, ProfitabilityModel, ProfitabilityNetwork, feature_frame,
)
from driver_demand.data import DataError
from driver_demand.train_profitability import _window, select_threshold, label_rates, feed_context, validate_training_source, prepare_observations


def known_order():
    return {"created_ts": "2025-12-21 12:00:00", "from_zone": "1", "to_zone": "2",
            "passenger_price": 300, "recommended_price": 320,
            "trip_distance_m": 4000, "trip_duration_s": 600}


def context():
    return {"driver_zone": "1", "pickup_m": 1000, "pickup_s": 200,
            "shift_elapsed_minutes": 60, "feed_count_30s": 2,
            "feed_orders_mean_30s": 10, "notification_count_30s": 1}


def row():
    return {**known_order(), **context(), "at": "2025-12-21 12:00:30"}


def test_target_columns_cannot_change_features():
    first = row()
    second = {**first, "status": "cancel", "final_price": 500000, "done_ts": "2099-01-01",
              "cancel_ts": "2025-12-21 12:00:31", "reaction_ts": "2099-01-01",
              "earnings": 500000, "outcome": "done"}
    np.testing.assert_array_equal(feature_frame(pd.DataFrame([first])), feature_frame(pd.DataFrame([second])))


def test_final_shift_never_accepted_as_training_source(tmp_path):
    path = tmp_path / "final_shift"
    path.mkdir()
    with pytest.raises(DataError, match="не может участвовать"):
        validate_training_source(path)


def test_training_rejects_unknown_pickup_target_and_masks_future_shift_start(tmp_path):
    raw, work = tmp_path / "raw", tmp_path / "work"
    raw.mkdir()
    work.mkdir()
    created = "2025-12-19 12:00:00"
    pd.DataFrame([{**known_order(), "order_id": key, "created_ts": created, "status": "done", "final_price": 300, "cancel_ts": None}
                  for key in [1, 2]]).to_csv(raw / "orders.csv", index=False)
    pd.DataFrame([{"order_id": 1, "driver_id": 1, "shift_id": 1, "bid_ts": "2025-12-19 12:00:05", "pickup_m": None,
                   "pickup_s": None, "outcome": "done", "done_ts": "2025-12-19 12:01:00"},
                  {"order_id": 2, "driver_id": 1, "shift_id": 1, "bid_ts": "2025-12-19 12:00:15", "pickup_m": 100,
                   "pickup_s": 30, "outcome": "done", "done_ts": "2025-12-19 12:02:00"}]).to_csv(raw / "bids.csv", index=False)
    pd.DataFrame([{"order_id": 2, "driver_id": 1, "shift_id": 1, "sent_ts": "2025-12-19 12:00:10", "driver_zone": "1", "pickup_m": 100}]).to_csv(raw / "smart_notifications.csv", index=False)
    pd.DataFrame([{"driver_id": 1, "shift_id": 1, "shift_start": "2025-12-19 12:00:20"}]).to_csv(raw / "shifts.csv", index=False)
    pd.DataFrame([{"driver_id": 1, "ts": created, "order_ids": "1;2", "driver_zone": "1"}]).to_csv(raw / "feed_snapshots.csv", index=False)
    (raw / "zone_demand.csv").write_text("zone,slot_start,orders\n", encoding="utf-8")
    (raw / "zone_distances.csv").write_text("zone_a,zone_b,distance_km\n", encoding="utf-8")
    frame, report = prepare_observations(raw, work)
    assert frame.order_id.tolist() == [2]
    assert report["excluded_unknown_pickup"] == 1
    assert report["future_shift_start_hidden"] == 1
    assert pd.isna(frame.iloc[0].shift_elapsed_minutes)


def test_feature_missing_history_explicit_and_finite():
    record = row()
    for key in ["feed_count_30s", "feed_orders_mean_30s", "notification_count_30s", "shift_elapsed_minutes"]:
        record[key] = None
    result = feature_frame(pd.DataFrame([record]))
    assert result.shape == (1, len(FEATURE_NAMES))
    assert np.isfinite(result).all()
    for feature in ["missing_feed", "missing_notifications", "missing_shift"]:
        assert result[0, FEATURE_NAMES.index(feature)] == 1


def test_history_window_excludes_same_timestamp_future_and_other_driver():
    count = _window(np.array([1, 1, 1, 1, 2]), np.array([69, 70, 99, 100, 99]),
                    np.array([1, 2, 1]), np.array([100, 100, 60]))
    assert count.tolist() == [2, 1, 0]


def test_history_window_preserves_unsorted_events_and_sums():
    count, total, _, _ = _window(np.array([1, 1, 1]), np.array([99, 101, 80]),
                                np.array([1]), np.array([100]), np.array([4, 99, 8]))
    assert count.tolist() == [2]
    assert total.tolist() == [12]


def test_missing_previous_feed_does_not_take_first_future_zone(tmp_path):
    raw, work = tmp_path / "raw", tmp_path / "work"
    raw.mkdir()
    work.mkdir()
    pd.DataFrame([{"driver_id": 1, "ts": "2025-12-19 12:00:10", "order_ids": "1;2", "driver_zone": "47"}]).to_csv(raw / "feed_snapshots.csv", index=False)
    frame = pd.DataFrame([{"driver_id": 1, "at": "2025-12-19 12:00:00", "driver_zone": None}])
    result = feed_context(raw, frame, work)
    assert result.iloc[0].driver_zone == "0"
    assert result.iloc[0].feed_count_30s == 0


@pytest.fixture
def artifact(tmp_path):
    model = ProfitabilityNetwork(2)
    with torch.no_grad():
        for parameter in model.parameters():
            parameter.zero_()
    torch.save({"state_dict": model.state_dict()}, tmp_path / "model.pt")
    manifest = {"feature_names": FEATURE_NAMES, "zones": ["1", "2"],
                "feature_mean": [0] * len(FEATURE_NAMES), "feature_std": [1] * len(FEATURE_NAMES),
                "max_train_ts": "2025-12-18 23:59:59", "temperature": 1,
                "decision_threshold": .6, "model_id": "test",
                "pickup_estimator": {"pickup_intercept_s": 0, "pickup_seconds_per_m": .2}}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return ProfitabilityModel(tmp_path)


def test_runtime_contract_uses_csv_recommendation(artifact):
    result = artifact.predict(known_order(), context(), at="2025-12-21 12:00:30")
    assert result["probability"] == .5
    assert result["profitable"] is False
    assert result["recommended_bid"] == 320
    assert result["estimated_gross_per_hour"] == 1350
    assert result["retrospective"] is False


def test_batch_preserves_order_and_matches_single_predictions(artifact):
    orders = [known_order(), {**known_order(), "passenger_price": 400}]
    values = artifact.predict_many(orders, [context(), context()], at="2025-12-21 12:00:30")
    assert values == [artifact.predict(order, context(), at="2025-12-21 12:00:30") for order in orders]
    assert values[1]["estimated_gross_per_hour"] > values[0]["estimated_gross_per_hour"]


def test_runtime_rejects_training_overlap_even_when_order_looks_valid(artifact):
    order = {**known_order(), "created_ts": "2025-12-18 12:00:00"}
    with pytest.raises(DataError, match="обучена"):
        artifact.predict(order, context(), at="2025-12-18 12:00:30")
    assert artifact.predict(order, context(), at="2025-12-18 12:00:30", retrospective=True)["retrospective"]


def test_runtime_rejects_future_order(artifact):
    with pytest.raises(DataError, match="ещё не появился"):
        artifact.predict(known_order(), context(), at="2025-12-21 11:59:59")


@pytest.mark.parametrize("price", [0, -1, float("nan"), float("inf")])
def test_runtime_rejects_unknown_price(artifact, price):
    with pytest.raises(DataError, match="цен"):
        artifact.predict({**known_order(), "passenger_price": price}, context(), at="2025-12-21 12:00:30")


def test_runtime_ignores_outcomes_and_future_fields(artifact):
    first = artifact.predict(known_order(), context(), at="2025-12-21 12:00:30")
    order = {**known_order(), "final_price": 10000, "status": "cancel", "done_ts": "2099-01-01"}
    assert artifact.predict(order, context(), at="2025-12-21 12:00:30") == first


def test_threshold_selection_uses_validation_precision_constraint():
    threshold, curve, goal = select_threshold(np.array([0, 0, 1, 1]), np.array([.1, .3, .7, .9]), minimum_precision=.8)
    assert goal
    assert threshold == .7
    assert len(curve) > 0


def test_labels_use_context_pickup_and_full_gross_without_expenses():
    frame = pd.DataFrame([{"pickup_m": 1000, "pickup_s": np.nan, "trip_duration_s": 600, "final_price": 300}])
    rates = label_rates(frame, {"pickup_intercept_s": 0, "pickup_seconds_per_m": .2})
    assert rates.tolist() == [1350]
