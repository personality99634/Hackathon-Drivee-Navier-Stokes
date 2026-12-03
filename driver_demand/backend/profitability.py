"""Small calibrated MLP for a documented gross-revenue quality proxy.

Only information visible at the observation time enters ``feature_frame``.
Outcome/status/final prices are intentionally never read here.
"""
from __future__ import annotations

import json
import hashlib
import math
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from torch import nn

from ..data import DataError, timestamp


FEATURE_NAMES = [
    "log_passenger_price", "log_recommended_price", "log_price_ratio",
    "log_trip_km", "log_trip_minutes", "log_pickup_km", "log_pickup_minutes",
    "log_quoted_gross_per_hour", "log_order_age_minutes", "log_shift_minutes",
    "log_feed_count_30s", "log_feed_orders_mean_30s", "log_notification_count_30s",
    "same_pickup_zone", "hour_sin", "hour_cos", "weekday_sin", "weekday_cos",
    "missing_recommended", "missing_trip_distance", "missing_trip_duration",
    "missing_pickup", "missing_shift", "missing_feed", "missing_notifications",
]
INPUT_COLUMNS = [
    "passenger_price", "recommended_price", "trip_distance_m", "trip_duration_s",
    "pickup_m", "pickup_s", "created_ts", "at", "from_zone", "to_zone", "driver_zone",
    "shift_elapsed_minutes", "feed_count_30s", "feed_orders_mean_30s", "notification_count_30s",
]


def feature_frame(frame: pd.DataFrame, *, pickup_intercept_s=0.0, pickup_seconds_per_m=0.2):
    """Return fixed, outcome-free numeric features; missing history is explicit."""
    def numeric(key):
        value = frame[key] if key in frame else pd.Series(np.nan, index=frame.index)
        return pd.to_numeric(value, errors="coerce").to_numpy(dtype=np.float64)

    def safe(value):
        return np.maximum(0, np.nan_to_num(value, nan=0.0, posinf=0.0, neginf=0.0))

    def missing(value):
        return (~np.isfinite(value) | (value < 0)).astype(float)

    passenger, recommended = numeric("passenger_price"), numeric("recommended_price")
    trip_m, trip_s = numeric("trip_distance_m"), numeric("trip_duration_s")
    pickup_m, pickup_s = numeric("pickup_m"), numeric("pickup_s")
    pickup_s = np.where(np.isfinite(pickup_s) & (pickup_s >= 0), pickup_s,
                        pickup_intercept_s + safe(pickup_m) * pickup_seconds_per_m)
    shift = numeric("shift_elapsed_minutes")
    feed_count, feed_orders = numeric("feed_count_30s"), numeric("feed_orders_mean_30s")
    notifications = numeric("notification_count_30s")
    at = pd.to_datetime(frame["at"])
    created = pd.to_datetime(frame.get("created_ts", frame["at"]), errors="coerce")
    age = (at - created).dt.total_seconds().to_numpy() / 60
    hour = at.dt.hour.to_numpy() + at.dt.minute.to_numpy() / 60 + at.dt.second.to_numpy() / 3600
    day = at.dt.dayofweek.to_numpy()
    same = (frame["from_zone"].astype(str) == frame["driver_zone"].astype(str)).to_numpy(dtype=float)
    denominator = np.maximum(60, safe(trip_s) + safe(pickup_s))
    values = [
        np.log1p(safe(passenger)), np.log1p(safe(recommended)),
        np.log((safe(passenger) + 1) / (safe(recommended) + 1)),
        np.log1p(safe(trip_m) / 1000), np.log1p(safe(trip_s) / 60),
        np.log1p(safe(pickup_m) / 1000), np.log1p(safe(pickup_s) / 60),
        np.log1p(safe(passenger) * 3600 / denominator), np.log1p(safe(age)), np.log1p(safe(shift)),
        np.log1p(safe(feed_count)), np.log1p(safe(feed_orders)), np.log1p(safe(notifications)),
        same, np.sin(hour * 2 * np.pi / 24), np.cos(hour * 2 * np.pi / 24),
        np.sin(day * 2 * np.pi / 7), np.cos(day * 2 * np.pi / 7),
        missing(recommended), missing(trip_m), missing(trip_s), missing(pickup_m),
        missing(shift), missing(feed_count), missing(notifications),
    ]
    result = np.stack(values, axis=1).astype(np.float32)
    if not np.isfinite(result).all():
        raise DataError("Нечисловые признаки классификатора выгодности")
    return result


class ProfitabilityNetwork(nn.Module):
    def __init__(self, zones=58, features=len(FEATURE_NAMES)):
        super().__init__()
        self.embedding = nn.Embedding(zones + 1, 4)
        self.layers = nn.Sequential(nn.Linear(features + 12, 48), nn.SiLU(),
                                    nn.Dropout(0.08), nn.Linear(48, 24), nn.SiLU(), nn.Linear(24, 1))

    def forward(self, x, zones):
        embedded = self.embedding(zones).reshape(len(x), -1)
        return self.layers(torch.cat((x, embedded), dim=1)).squeeze(-1)


def encode_zones(frame, mapping):
    unknown = len(mapping)
    return np.stack([frame[column].astype(str).map(mapping).fillna(unknown).to_numpy(dtype=np.int64)
                     for column in ("driver_zone", "from_zone", "to_zone")], axis=1)


class ProfitabilityModel:
    def __init__(self, artifact_dir):
        self.directory = Path(artifact_dir)
        self.manifest = json.loads((self.directory / "manifest.json").read_text(encoding="utf-8"))
        if self.manifest.get("feature_names") != FEATURE_NAMES:
            raise DataError("Несовместимая версия признаков выгодности")
        expected = self.manifest.get("model_sha256")
        if expected and hashlib.sha256((self.directory / "model.pt").read_bytes()).hexdigest() != expected:
            raise DataError("Контрольная сумма модели выгодности не совпадает")
        payload = torch.load(self.directory / "model.pt", map_location="cpu", weights_only=True)
        self.mapping = {str(zone): i for i, zone in enumerate(self.manifest["zones"])}
        self.model = ProfitabilityNetwork(len(self.mapping))
        self.model.load_state_dict(payload["state_dict"])
        self.model.eval()
        self.mean = np.asarray(self.manifest["feature_mean"], dtype=np.float32)
        self.std = np.asarray(self.manifest["feature_std"], dtype=np.float32)
        self.cutoff = timestamp(self.manifest["max_train_ts"])

    @torch.inference_mode()
    def predict(self, order, context, *, at, retrospective=False):
        return self.predict_many([order], [context], at=at, retrospective=retrospective)[0]

    @torch.inference_mode()
    def predict_many(self, orders, contexts, *, at, retrospective=False):
        """One vectorized forward pass for a complete feed; caller preserves order."""
        if len(orders) != len(contexts):
            raise DataError("Число заказов и контекстов не совпадает")
        if not orders:
            return []
        at = timestamp(at)
        if at <= self.cutoff and not retrospective:
            raise DataError(f"Модель обучена до {self.cutoff}; нужен более поздний период")
        rows = []
        for order, context in zip(orders, contexts):
            # Explicit allowlist prevents accidental outcome leakage from archive dicts.
            row = {key: order.get(key) for key in (
                "passenger_price", "recommended_price", "trip_distance_m", "trip_duration_s",
                "from_zone", "to_zone", "created_ts")}
            row.update({key: context.get(key) for key in (
                "driver_zone", "pickup_m", "pickup_s", "shift_elapsed_minutes", "feed_count_30s",
                "feed_orders_mean_30s", "notification_count_30s")})
            row["at"] = at
            price = float(row.get("passenger_price") or 0)
            if not math.isfinite(price) or price <= 0:
                raise DataError("Для оценки нужна известная положительная цена пассажира")
            created = row.get("created_ts")
            if created is not None and timestamp(created) > at:
                raise DataError("Заказ ещё не появился в момент оценки")
            if created is None:
                row["created_ts"] = at
            rows.append(row)
        calibration = self.manifest["pickup_estimator"]
        frame = pd.DataFrame(rows)
        x = (feature_frame(frame, **calibration) - self.mean) / self.std
        z = encode_zones(frame, self.mapping)
        logits = self.model(torch.from_numpy(x), torch.from_numpy(z)).numpy()
        temperature = float(self.manifest["temperature"])
        probabilities = 1 / (1 + np.exp(-np.clip(logits / temperature, -60, 60)))
        threshold = float(self.manifest["decision_threshold"])
        result = []
        for row, probability in zip(rows, probabilities):
            price = float(row["passenger_price"])
            recommendation = row.get("recommended_price")
            try:
                recommendation = float(recommendation)
            except (TypeError, ValueError):
                recommendation = float("nan")
            has_recommendation = math.isfinite(recommendation) and recommendation > 0
            if not has_recommendation:
                recommendation = price
            pickup_m = float(row.get("pickup_m") or 0)
            pickup_s = row.get("pickup_s")
            if pickup_s is None or not np.isfinite(float(pickup_s)) or float(pickup_s) < 0:
                pickup_s = calibration["pickup_intercept_s"] + max(0, pickup_m) * calibration["pickup_seconds_per_m"]
            trip_s = float(row.get("trip_duration_s") or 0)
            gross = price * 3600 / max(60, float(pickup_s) + trip_s)
            result.append({"probability": round(float(probability), 6), "profitable": bool(probability >= threshold),
                           "recommended_bid": round(recommendation, 2),
                           "estimated_gross_per_hour": round(gross, 2), "cutoff": str(self.cutoff),
                           "threshold": threshold, "model_id": self.manifest["model_id"],
                           "label_provenance": "completed_order_high_gross_rate_proxy",
                           "retrospective": bool(at <= self.cutoff),
                           "bid_source": "known_recommended_price" if has_recommendation else "known_price"})
        return result
