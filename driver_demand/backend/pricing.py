from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from torch import nn

from ..data import DataError, timestamp
from .storage import Store


def bid_features(frame):
    def col(name):
        return frame[name].to_numpy(dtype=np.float32)

    price = col("bid_price")
    passenger = col("passenger_price")
    recommended = col("recommended_price")
    at = pd.to_datetime(frame.bid_ts)
    hour = at.dt.hour.to_numpy() + at.dt.minute.to_numpy() / 60
    day = at.dt.dayofweek.to_numpy()
    return np.stack(
        [
            np.log((price + 1) / (passenger + 1)),
            np.log((price + 1) / (recommended + 1)),
            np.log1p(col("pickup_m") / 1000),
            np.log1p(col("pickup_s") / 60),
            np.log1p(col("trip_distance_m") / 1000),
            np.log1p(col("trip_duration_s") / 60),
            np.log1p(passenger),
            np.log1p(recommended),
            np.sin(hour * 2 * np.pi / 24),
            np.cos(hour * 2 * np.pi / 24),
            np.sin(day * 2 * np.pi / 7),
            np.cos(day * 2 * np.pi / 7),
            (frame.source == "smartnotif").to_numpy(dtype=float),
        ],
        axis=1,
    ).astype(np.float32)


class BidNetwork(nn.Module):
    def __init__(self, zones):
        super().__init__()
        self.embedding = nn.Embedding(zones + 1, 6)
        self.layers = nn.Sequential(
            nn.Linear(25, 64),
            nn.SiLU(),
            nn.Dropout(0.1),
            nn.Linear(64, 32),
            nn.SiLU(),
            nn.Linear(32, 1),
        )

    def forward(self, x, z):
        return self.layers(
            torch.cat((x, self.embedding(z[:, 0]), self.embedding(z[:, 1])), dim=1)
        ).squeeze(-1)


@torch.inference_mode()
def logits(model, x, z):
    model.eval()
    return np.concatenate(
        [
            model(
                torch.from_numpy(x[i : i + 8192]),
                torch.as_tensor(z[i : i + 8192], dtype=torch.long),
            ).numpy()
            for i in range(0, len(x), 8192)
        ]
    )


def binary_metrics(y, p):
    p = np.clip(p, 1e-7, 1 - 1e-7)
    return {
        "log_loss": float(-(y * np.log(p) + (1 - y) * np.log(1 - p)).mean()),
        "brier": float(np.square(y - p).mean()),
        "observed_acceptance": float(y.mean()),
        "mean_probability": float(p.mean()),
        "examples": len(y),
    }


def train_pricing(database, output, epochs=15, seed=42):
    if epochs < 1:
        raise DataError("pricing-epochs должно быть положительным")
    store = Store(database)
    output = Path(output)
    if (output / "pricing.pt").exists():
        raise DataError("Модель ставок уже существует")
    with store.connect() as db:
        frame = pd.read_sql_query(
            """SELECT b.*,o.created_ts,o.from_zone,o.to_zone,o.trip_distance_m,o.trip_duration_s,
                                   o.passenger_price,o.recommended_price FROM bids b JOIN orders o ON o.order_id=b.order_id
                                   WHERE b.outcome IN ('done','decline','outbid','cancel') AND b.pickup_m IS NOT NULL AND b.pickup_s IS NOT NULL""",
            db,
        )
    frame = frame[
        (frame.outcome.isin(["decline", "outbid"])) | frame.accept_ts.notna()
    ].copy()
    if len(frame) < 200:
        raise DataError("Для модели ставки нужно хотя бы 200 разрешённых ставок")
    frame = frame.sort_values(["created_ts", "order_id", "bid_ts"]).reset_index(
        drop=True
    )
    order_times = (
        frame[["order_id", "created_ts"]]
        .drop_duplicates()
        .sort_values(["created_ts", "order_id"])
    )
    # Split entire orders, using temporal boundaries; competing bids never cross partitions.
    n = len(order_times)
    c1 = order_times.iloc[int(n * 0.7)].created_ts
    c2 = order_times.iloc[int(n * 0.85)].created_ts
    masks = {
        "train": (frame.created_ts < c1).to_numpy(),
        "validation": ((frame.created_ts >= c1) & (frame.created_ts < c2)).to_numpy(),
        "test": (frame.created_ts >= c2).to_numpy(),
    }
    if any(mask.sum() < 20 for mask in masks.values()):
        raise DataError("Слишком мало ставок в одном из временных разделов")
    y = frame.accept_ts.notna().to_numpy(dtype=np.float32)
    zones = store.metadata("zones")
    mapping = {z: i for i, z in enumerate(zones)}
    z = np.stack(
        [
            frame.from_zone.map(mapping).fillna(len(zones)),
            frame.to_zone.map(mapping).fillna(len(zones)),
        ],
        axis=1,
    ).astype(np.int64)
    raw = bid_features(frame)
    mean = raw[masks["train"]].mean(axis=0)
    std = np.maximum(raw[masks["train"]].std(axis=0), 0.1)
    x = (raw - mean) / std
    torch.manual_seed(seed)
    torch.set_num_threads(2)
    model = BidNetwork(len(zones))
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.002)
    loss_fn = nn.BCEWithLogitsLoss()
    indices = np.flatnonzero(masks["train"])
    train_x = torch.from_numpy(x[indices])
    train_z = torch.from_numpy(z[indices])
    train_y = torch.from_numpy(y[indices])
    best = float("inf")
    saved = None
    stale = 0
    history = []
    v = masks["validation"]
    for epoch in range(epochs):
        model.train()
        for ix in torch.randperm(len(indices)).split(4096):
            optimizer.zero_grad(set_to_none=True)
            loss = loss_fn(model(train_x[ix], train_z[ix]), train_y[ix])
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 5)
            optimizer.step()
        p = 1 / (1 + np.exp(-np.clip(logits(model, x[v], z[v]), -30, 30)))
        score = binary_metrics(y[v], p)["log_loss"]
        history.append({"epoch": epoch + 1, "validation_log_loss": score})
        print(f"Bid epoch {epoch+1}/{epochs}, logloss={score:.4f}", flush=True)
        if score < best - 1e-5:
            best = score
            saved = deepcopy(model.state_dict())
            stale = 0
        else:
            stale += 1
            if stale >= 4:
                break
    model.load_state_dict(saved)
    val_logits = torch.from_numpy(logits(model, x[v], z[v]))
    val_y = torch.from_numpy(y[v])
    log_temperature = torch.tensor(0.0, requires_grad=True)
    calibration = torch.optim.LBFGS([log_temperature], max_iter=30, lr=0.1)

    def closure():
        calibration.zero_grad()
        loss = loss_fn(val_logits / torch.exp(log_temperature).clamp(0.25, 4), val_y)
        loss.backward()
        return loss

    calibration.step(closure)
    temperature = float(torch.exp(log_temperature).detach().clamp(0.25, 4))
    base_rate = float(y[masks["train"]].mean())
    reports = {}
    for name in ("validation", "test"):
        mask = masks[name]
        p = 1 / (
            1 + np.exp(-np.clip(logits(model, x[mask], z[mask]) / temperature, -30, 30))
        )
        reports[name] = {
            "neural": binary_metrics(y[mask], p),
            "constant_baseline": binary_metrics(
                y[mask], np.full(mask.sum(), base_rate)
            ),
        }
    ratios = (frame.bid_price / (frame.passenger_price + 1)).to_numpy()[masks["train"]]
    accepted = frame[masks["train"] & (y == 1)]
    completion = float((accepted.outcome == "done").mean())
    archive_end = max(
        [
            store.metadata("archive_end"),
            *frame.resolved_ts.dropna().tolist(),
            *frame.bid_ts.dropna().tolist(),
        ]
    )
    artifact = {
        "version": 1,
        "state_dict": model.state_dict(),
        "zones": zones,
        "mean": torch.from_numpy(mean),
        "std": torch.from_numpy(std),
        "temperature": temperature,
        "base_acceptance": base_rate,
        "completion_given_acceptance": completion,
        "ratio_limits": [
            float(np.quantile(ratios, 0.05)),
            float(np.quantile(ratios, 0.95)),
        ],
        "available_from": archive_end,
        "passenger_history_trained": False,
    }
    report = {
        "history": history,
        "metrics": reports,
        "temperature": temperature,
        "training_examples": int(masks["train"].sum()),
        "unknown_resolution_times": int(frame.resolved_ts.isna().sum()),
        "passenger_id_in_archive": False,
        "evaluation": "retrospective chronological split by order creation; some negative resolution times are absent",
        "limitations": [
            "Наблюдаемая связь цены и принятия не гарантирует причинный эффект изменения цены",
            "В исходном архиве нет passenger_id; персональная калибровка начнётся с живых событий",
            "Для части проигравших ставок нет времени решения; модель разрешена только после конца выгрузки",
        ],
    }
    output.mkdir(parents=True, exist_ok=True)
    torch.save(artifact, output / "pricing.pt")
    (output / "pricing_metrics.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    return report


class PriceAdvisor:
    def __init__(self, store, model_path):
        self.replay_retrospective = False
        self.store = store
        self.artifact = torch.load(
            Path(model_path) / "pricing.pt", weights_only=True, map_location="cpu"
        )
        self.mapping = {z: i for i, z in enumerate(self.artifact["zones"])}
        self.model = BidNetwork(len(self.mapping))
        self.model.load_state_dict(self.artifact["state_dict"])
        self.model.eval()

    @torch.inference_mode()
    def passenger_history(self, passenger_id, at):
        if not passenger_id:
            return {
                "resolved_bids": 0,
                "accepted_bids": 0,
                "mode": "cold_start",
            }, np.zeros(2)
        rows = self.store.rows(
            """SELECT b.*,o.passenger_price,o.recommended_price,o.from_zone,o.to_zone,o.trip_distance_m,o.trip_duration_s
                                FROM bids b JOIN orders o ON o.order_id=b.order_id
                                WHERE o.passenger_id=? AND b.resolved_ts<? AND b.outcome IN ('done','decline','outbid','cancel')
                                AND (b.outcome!='cancel' OR b.accept_ts IS NOT NULL)
                                AND b.pickup_m IS NOT NULL AND b.pickup_s IS NOT NULL
                                ORDER BY b.resolved_ts DESC LIMIT 200""",
            (passenger_id, str(timestamp(at))),
        )
        accepted = [r for r in rows if r["accept_ts"] is not None]
        correction = np.zeros(2)
        if len(rows) >= 8:
            frame = pd.DataFrame(rows)
            raw = bid_features(frame)
            x = (raw - self.artifact["mean"].numpy()) / self.artifact["std"].numpy()
            z = np.stack(
                [
                    frame.from_zone.map(self.mapping).fillna(len(self.mapping)),
                    frame.to_zone.map(self.mapping).fillna(len(self.mapping)),
                ],
                axis=1,
            ).astype(np.int64)
            prior = (
                self.model(torch.from_numpy(x), torch.from_numpy(z)).numpy()
                / self.artifact["temperature"]
            )
            design = np.column_stack((np.ones(len(rows)), raw[:, 0]))
            labels = frame.accept_ts.notna().to_numpy(dtype=float)
            penalty = np.diag([5.0, 20.0])
            # Regularized local calibration: both acceptance tendency and price response.
            for _ in range(8):
                probability = 1 / (
                    1 + np.exp(-np.clip(prior + design @ correction, -30, 30))
                )
                hessian = (
                    design.T @ (design * (probability * (1 - probability))[:, None])
                    + penalty
                )
                gradient = design.T @ (probability - labels) + penalty @ correction
                correction = np.clip(
                    correction - np.linalg.solve(hessian, gradient), -2, 2
                )
        summary = {
            "resolved_bids": len(rows),
            "accepted_bids": len(accepted),
            "mode": "personalized_calibration" if len(rows) >= 8 else "cold_start",
            "mean_accepted_price_ratio": (
                float(
                    np.mean(
                        [r["bid_price"] / (r["passenger_price"] + 1) for r in accepted]
                    )
                )
                if accepted
                else None
            ),
        }
        return summary, correction

    @torch.inference_mode()
    def quote(self, order, driver_profile, pickup_km, pickup_minutes, at):
        at = timestamp(at)
        if (
            at < timestamp(self.artifact["available_from"])
            and not self.replay_retrospective
        ):
            raise DataError(
                "Модель ставок использует завершённую выгрузку; для этого времени нужна более ранняя модель"
            )
        p = driver_profile
        duration = pickup_minutes + order["trip_duration_s"] / 60
        # The persisted threshold keeps its legacy name, but now targets revenue.
        # Commission and operating costs are outside this prototype's calculation.
        floor = p.minimum_net_per_hour * duration / 60
        anchor = max(float(order["passenger_price"]), 1)
        low, high = self.artifact["ratio_limits"]
        low = max(0.25, low)
        high = min(3, max(high, low))
        grid = np.linspace(anchor * low, anchor * high, 25)
        rounded = np.round(grid / 10) * 10 if anchor * high >= 10 else np.round(grid, 2)
        prices = np.unique(np.clip(rounded, anchor * low, anchor * high))
        prices = prices[prices > 0]
        frame = pd.DataFrame(
            [
                {
                    **order,
                    "bid_price": float(price),
                    "pickup_m": pickup_km * 1000,
                    "pickup_s": pickup_minutes * 60,
                    "bid_ts": str(at),
                    "source": "feed",
                }
                for price in prices
            ]
        )
        x = (bid_features(frame) - self.artifact["mean"].numpy()) / self.artifact[
            "std"
        ].numpy()
        z = np.tile(
            [
                self.mapping.get(order["from_zone"], len(self.mapping)),
                self.mapping.get(order["to_zone"], len(self.mapping)),
            ],
            (len(prices), 1),
        )
        score = (
            self.model(
                torch.from_numpy(x), torch.as_tensor(z, dtype=torch.long)
            ).numpy()
            / self.artifact["temperature"]
        )
        history, correction = self.passenger_history(order.get("passenger_id"), at)
        if history["mode"] == "personalized_calibration":
            score += correction[0] + correction[1] * np.log((prices + 1) / (anchor + 1))
        probability = 1 / (1 + np.exp(-np.clip(score, -30, 30)))
        revenue = prices
        expected = probability * self.artifact["completion_given_acceptance"] * revenue
        eligible = prices >= floor
        choices = [
            {
                "price": float(price),
                "acceptance_probability": round(float(probability[i]), 4),
                "revenue_if_completed": round(float(revenue[i]), 2),
                "expected_revenue_per_attempt": round(float(expected[i]), 2),
                # Compatibility aliases for older Android clients.
                "net_if_completed": round(float(revenue[i]), 2),
                "expected_net_per_attempt": round(float(expected[i]), 2),
                "meets_income_floor": bool(eligible[i]),
            }
            for i, price in enumerate(prices)
        ]
        best = (
            int(np.argmax(np.where(eligible, expected, -np.inf)))
            if eligible.any()
            else None
        )
        return {
            "retrospective_demo": self.replay_retrospective,
            "income_basis": "gross_revenue",
            "recommended_price": float(prices[best]) if best is not None else None,
            "minimum_economic_price": round(float(floor), 2),
            "recommended": choices[best] if best is not None else None,
            "alternatives": choices,
            "passenger_context": history,
            "estimated_duration_minutes": round(duration, 2),
            "status": (
                "estimated"
                if best is not None
                else "no_price_within_observed_range_meets_driver_floor"
            ),
            "limitations": [
                "Вероятность принятия — оценка по историческим ставкам, а не гарантия выигрыша",
                "Цена ограничена диапазоном, представленным в обучении; поиск за его пределами не выполняется",
            ],
        }
