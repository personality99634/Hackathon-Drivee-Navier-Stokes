import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from driver_demand.api import create_app
from driver_demand.data import DataError, load_demand
from driver_demand.demo import generate
from driver_demand.observations import Observations
from driver_demand.predictor import Predictor
from driver_demand.training import TrainConfig, fit_baseline, train


@pytest.fixture(scope="module")
def pipeline(tmp_path_factory):
    root = tmp_path_factory.mktemp("pipeline")
    data, artifact = root / "data", root / "model"
    generate(data, days=4, zones=3)
    report = train(
        data, artifact, TrainConfig(epochs=3, batch_size=256, hidden=16, threads=1)
    )
    return data, artifact, report


def test_train_save_reload_and_finite_predictions(pipeline):
    data, artifact, report = pipeline
    assert (artifact / "model.pt").exists()
    assert report["train_examples_with_context"] > 0
    assert np.isfinite(
        report["metrics"]["test"]["neural_with_available_context"]["mae"]
    )
    predictor = Predictor(artifact, threads=1)
    result = predictor.forecast(
        text="Спрос на 30 минут",
        as_of="2026-10-05 00:00:00",
        observations=Observations.from_directory(data),
        driver_id="1",
    )
    assert result["context_used"]
    assert result["horizon_minutes"] == 30
    assert len(result["zones"]) == 3
    for row in result["zones"]:
        assert row["expected_orders"] >= 0
        assert (
            abs(row["expected_orders"] - sum(row["expected_orders_by_15min"][:2]))
            < 0.003
        )
    assert (
        result["top_zones"][0]["expected_orders"]
        >= result["top_zones"][-1]["expected_orders"]
    )
    repeat = Predictor(artifact, threads=1).forecast(
        text="Спрос на 30 минут",
        as_of="2026-10-05 00:00:00",
        observations=Observations.from_directory(data),
        driver_id="1",
    )
    assert repeat["zones"] == result["zones"]


def test_calendar_fallback_partial_slot_and_history_guard(pipeline):
    _, artifact, _ = pipeline
    predictor = Predictor(artifact, threads=1)
    result = predictor.forecast(as_of="2026-10-05 00:07:00")
    assert not result["context_used"]
    assert result["forecast_start"] == "2026-10-05 00:15:00"
    with pytest.raises(DataError, match="validation"):
        predictor.forecast(as_of="2026-10-01 00:00:00")


def test_baseline_fits_only_training_period(pipeline):
    data, _, _ = pipeline
    panel = load_demand(data)
    boundary = 200
    before = fit_baseline(panel, boundary)
    panel.counts[boundary:] = 999999
    np.testing.assert_array_equal(before, fit_baseline(panel, boundary))


def test_api_forecast_and_validation(pipeline):
    _, artifact, _ = pipeline
    client = TestClient(create_app(str(artifact)))
    assert client.get("/health").status_code == 200
    response = client.post(
        "/forecast", json={"text": "Спрос на 15 минут", "as_of": "2026-10-05 00:00:00"}
    )
    assert response.status_code == 200
    assert response.json()["horizon_minutes"] == 15
    assert (
        client.post("/forecast", json={"text": "Спрос на 90 минут"}).status_code == 422
    )
    assert client.post("/forecast", json={"top_k": 0}).status_code == 422
    assert (
        client.post(
            "/forecast", json={"as_of": "2026-10-05T00:00:00+09:00"}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/forecast",
            json={
                "driver_id": "1",
                "observations": {"feed_snapshots": [{"driver_id": "2"}]},
            },
        ).status_code
        == 422
    )


def test_model_does_not_consume_outcomes(pipeline):
    data, _, _ = pipeline
    before = Observations.from_directory(data).features(
        "1", "2026-10-05 00:00:00", ["1", "2", "3"], {}
    )
    orders = pd.read_csv(data / "orders.csv")
    orders["final_price"] = -999999
    orders["status"] = "changed future outcome"
    orders.to_csv(data / "orders.csv", index=False)
    after = Observations.from_directory(data).features(
        "1", "2026-10-05 00:00:00", ["1", "2", "3"], {}
    )
    np.testing.assert_array_equal(before, after)
