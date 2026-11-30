from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import threading

import numpy as np
import pandas as pd
import torch
from torch import nn

from ..data import DataError, DemandPanel, SLOT, timestamp
from ..training import fit_baseline, split_ranges
from .storage import Store

LAGS = (1, 4, 96, 672)
WINDOWS = (4, 16, 96)
CONTEXT_SIZE = (len(LAGS) + len(WINDOWS)) * 2
TRAIN_HORIZONS = (0, 1, 3, 7, 15, 31, 47, 63, 95)


def context_at(history: np.ndarray, index: int):
    columns = []
    for lag in LAGS:
        value = (
            history[index - lag] if index >= lag else np.full(history.shape[1], np.nan)
        )
        columns.extend(
            (np.log1p(np.nan_to_num(value, nan=0)), np.isfinite(value).astype(float))
        )
    for window in WINDOWS:
        values = history[max(0, index - window) : index]
        count = np.isfinite(values).sum(axis=0)
        means = np.nansum(values, axis=0) / np.maximum(count, 1)
        columns.extend((np.log1p(means), count / window))
    return np.stack(columns, axis=-1).astype(np.float32)


def calendar(at, horizon):
    at = pd.DatetimeIndex(at)
    minute = at.hour.to_numpy() * 60 + at.minute.to_numpy()
    day = at.dayofweek.to_numpy()
    return np.stack(
        [
            np.sin(minute * 2 * np.pi / 1440),
            np.cos(minute * 2 * np.pi / 1440),
            np.sin(day * 2 * np.pi / 7),
            np.cos(day * 2 * np.pi / 7),
            (day >= 5).astype(float),
            np.asarray(horizon) / 96,
        ],
        axis=-1,
    ).astype(np.float32)


class CityNetwork(nn.Module):
    def __init__(self, zones):
        super().__init__()
        self.embedding = nn.Embedding(zones, 12)
        self.layers = nn.Sequential(
            nn.Linear(12 + 6 + CONTEXT_SIZE, 64),
            nn.SiLU(),
            nn.Linear(64, 64),
            nn.SiLU(),
            nn.Linear(64, 1),
        )

    def forward(self, x, z):
        if self.training:
            keep = (torch.rand((len(x), 1), device=x.device) > 0.15).float()
            x = torch.cat((x[:, :6], x[:, 6:] * keep), dim=1)
        log_rate = self.layers(torch.cat((x, self.embedding(z)), dim=1)).squeeze(-1)
        return torch.exp(torch.clamp(log_rate, -10, 12))


def panel_from_store(store):
    with store.connect() as db:
        frame = pd.read_sql_query(
            "SELECT slot_start,zone,orders FROM zone_slots ORDER BY slot_start", db
        )
    if frame.empty:
        raise DataError("Сначала импортируйте архив города")
    frame["slot_start"] = pd.to_datetime(frame.slot_start)
    zones = store.metadata("zones")
    wide = frame.pivot(index="slot_start", columns="zone", values="orders").reindex(
        columns=zones
    )
    slots = pd.date_range(wide.index.min(), wide.index.max(), freq="15min")
    return DemandPanel(slots, zones, wide.reindex(slots).to_numpy(dtype=np.float32))


def training_arrays(panel, start, end):
    xs, ys, zs, origins, hs = [], [], [], [], []
    for origin in range(start, end):
        context = context_at(panel.counts, origin)
        for h in TRAIN_HORIZONS:
            if origin + h >= end:
                continue
            values = panel.counts[origin + h]
            good = np.isfinite(values)
            cal = calendar([panel.slots[origin + h]], [h])[0]
            x = np.concatenate((np.tile(cal, (len(panel.zones), 1)), context), axis=1)
            xs.append(x[good])
            ys.append(values[good])
            zs.append(np.flatnonzero(good))
            origins.append(np.full(good.sum(), origin))
            hs.append(np.full(good.sum(), h))
    if not xs:
        raise DataError("Нет примеров прогноза города")
    return {
        "x": np.concatenate(xs),
        "y": np.concatenate(ys),
        "z": np.concatenate(zs),
        "t": np.concatenate(origins),
        "h": np.concatenate(hs),
    }


@torch.inference_mode()
def infer(model, data):
    model.eval()
    return np.concatenate(
        [
            model(
                torch.from_numpy(data["x"][i : i + 8192]),
                torch.as_tensor(data["z"][i : i + 8192], dtype=torch.long),
            ).numpy()
            for i in range(0, len(data["y"]), 8192)
        ]
    )


def measure(y, p):
    error = p.astype(float) - y
    return {
        "mae": float(np.abs(error).mean()),
        "rmse": float(np.sqrt(np.square(error).mean())),
        "wape": float(np.abs(error).sum() / y.sum()) if y.sum() > 0 else None,
    }


def economics_profile(store, panel, train_end):
    cutoff = str(panel.slots[train_end - 1] + SLOT)
    with store.connect() as db:
        means = pd.read_sql_query(
            """SELECT from_zone AS zone,AVG(passenger_price) AS fare,AVG(trip_distance_m)/1000 AS distance_km,
                                    AVG(trip_duration_s)/60 AS trip_minutes FROM orders WHERE created_ts<? GROUP BY from_zone""",
            db,
            params=(cutoff,),
        )
        supply = pd.read_sql_query(
            "SELECT zone,slot_start,drivers_with_bids FROM zone_slots WHERE slot_start<?",
            db,
            params=(cutoff,),
        )
    mean_lookup = means.set_index("zone").to_dict("index")
    supply["hour"] = pd.to_datetime(supply.slot_start).dt.hour
    grouped = supply.groupby(["zone", "hour"]).drivers_with_bids.mean()
    profile = {}
    for zone in panel.zones:
        row = mean_lookup.get(
            zone, {"fare": 200.0, "distance_km": 3.0, "trip_minutes": 10.0}
        )
        row["competition_by_hour"] = [
            (
                max(1.0, float(grouped.get((zone, h), 1) or 1))
                if np.isfinite(grouped.get((zone, h), 1))
                else 1.0
            )
            for h in range(24)
        ]
        profile[zone] = {
            k: float(v) if not isinstance(v, list) else v for k, v in row.items()
        }
    return profile


def train_city(database, output, epochs=20, seed=42):
    if epochs < 1:
        raise DataError("epochs должно быть положительным")
    store = Store(database)
    output = Path(output)
    if store.metadata("import_status") != "complete":
        raise DataError("Архив не импортирован полностью")
    if output.exists() and any(output.iterdir()):
        raise DataError("Укажите новую папку модели")
    torch.set_num_threads(2)
    torch.manual_seed(seed)
    np.random.seed(seed)
    panel = panel_from_store(store)
    ranges = split_ranges(len(panel.slots))
    batches = {name: training_arrays(panel, *bounds) for name, bounds in ranges.items()}
    profile = fit_baseline(panel, ranges["train"][1])
    model = CityNetwork(len(panel.zones))
    with torch.no_grad():
        model.layers[-1].bias.fill_(
            float(np.log(max(batches["train"]["y"].mean(), 0.01)))
        )
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.002, weight_decay=1e-4)
    loss_fn = nn.PoissonNLLLoss(log_input=False)
    batch = batches["train"]
    x = torch.from_numpy(batch["x"])
    z = torch.as_tensor(batch["z"], dtype=torch.long)
    y = torch.from_numpy(batch["y"])
    best = float("inf")
    saved = None
    stale = 0
    history = []
    for epoch in range(epochs):
        model.train()
        for indices in torch.randperm(len(y)).split(4096):
            optimizer.zero_grad(set_to_none=True)
            loss = loss_fn(model(x[indices], z[indices]), y[indices])
            if not torch.isfinite(loss):
                raise DataError("Нечисловая ошибка обучения")
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 5)
            optimizer.step()
        score = measure(
            batches["validation"]["y"], infer(model, batches["validation"])
        )["mae"]
        history.append({"epoch": epoch + 1, "validation_mae": score})
        print(f"City epoch {epoch+1}/{epochs}, MAE={score:.3f}", flush=True)
        if score < best - 1e-5:
            best = score
            saved = deepcopy(model.state_dict())
            stale = 0
        else:
            stale += 1
            if stale >= 5:
                break
    model.load_state_dict(saved)
    report = {
        "history": history,
        "periods": {},
        "metrics": {},
        "scope": "all city orders; one shared model; horizons to 24 hours",
    }
    for name, (start, end) in ranges.items():
        report["periods"][name] = {
            "start": str(panel.slots[start]),
            "end_exclusive": str(panel.slots[end - 1] + SLOT),
            "examples": len(batches[name]["y"]),
        }
    for name in ("validation", "test"):
        b = batches[name]
        prediction = infer(model, b)
        target_times = panel.slots[b["t"] + b["h"]]
        baseline = profile[b["z"], target_times.dayofweek, target_times.hour]
        report["metrics"][name] = {
            "neural": measure(b["y"], prediction),
            "seasonal_baseline": measure(b["y"], baseline),
            "by_horizon_minutes": {
                str((h + 1) * 15): measure(b["y"][b["h"] == h], prediction[b["h"] == h])
                for h in TRAIN_HORIZONS
            },
        }
    output.mkdir(parents=True)
    artifact = {
        "version": 1,
        "state_dict": model.state_dict(),
        "zones": panel.zones,
        "baseline": torch.from_numpy(profile),
        "train_end": report["periods"]["train"]["end_exclusive"],
        "validation_end": report["periods"]["validation"]["end_exclusive"],
        "data_end": str(panel.slots[-1] + SLOT),
        "economics": economics_profile(store, panel, ranges["train"][1]),
    }
    torch.save(artifact, output / "city.pt")
    (output / "city_metrics.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    return report


class CityForecaster:
    def __init__(self, store: Store, model_path):
        self.store = store
        self.replay_retrospective = False
        self.artifact = torch.load(
            Path(model_path) / "city.pt", weights_only=True, map_location="cpu"
        )
        self.zones = self.artifact["zones"]
        self.model = CityNetwork(len(self.zones))
        self.model.load_state_dict(self.artifact["state_dict"])
        self.model.eval()
        self._lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._cache = {}
        self.quality_warning = None
        metrics_path = Path(model_path) / "city_metrics.json"
        if metrics_path.exists():
            scores = json.loads(metrics_path.read_text(encoding="utf-8"))["metrics"][
                "validation"
            ]
            if scores["neural"]["mae"] >= scores["seasonal_baseline"]["mae"]:
                self.quality_warning = "На валидации нейросеть пока не превзошла сезонный прогноз по MAE; преимущество модели не подтверждено"
        torch.set_num_threads(2)

    def history(self, at):
        end = timestamp(at).floor("15min")
        start = end - pd.Timedelta(days=7)
        slots = pd.date_range(start, end - SLOT, freq="15min")
        with self.store.connect() as db:
            coverage = db.execute(
                "SELECT start_ts,end_ts FROM coverage WHERE end_ts>? AND start_ts<?",
                (str(start), str(end)),
            ).fetchall()
            grouped = pd.read_sql_query(
                "SELECT slot_start,zone,orders FROM zone_slots WHERE slot_start>=? AND slot_start<?",
                db,
                params=(str(start), str(end)),
            )
        known = np.zeros(len(slots), dtype=bool)
        for left, right in coverage:
            known |= (slots >= timestamp(left)) & (slots + SLOT <= timestamp(right))
        counts = np.full((len(slots), len(self.zones)), np.nan, dtype=np.float32)
        counts[known] = 0
        zmap = {z: i for i, z in enumerate(self.zones)}
        for row in grouped.itertuples(index=False):
            index = int((timestamp(row.slot_start) - start) / SLOT)
            if row.zone in zmap and known[index]:
                counts[index, zmap[row.zone]] = row.orders
        return counts, bool(known[-1]), str(end)

    @torch.inference_mode()
    def forecast(self, at, steps=96):
        at = timestamp(at)
        if not 1 <= steps <= 96:
            raise DataError("Поддерживается от 1 до 96 интервалов")
        if (
            at < timestamp(self.artifact["validation_end"])
            and not self.replay_retrospective
        ):
            raise DataError(
                "Для этого времени нужна модель, обученная на более ранней истории"
            )
        key = (
            str(at.ceil("15min")),
            str(at.floor("15min")),
            steps,
            self.store.metadata("market_revision", 0),
        )
        with self._cache_lock:
            if key in self._cache:
                return self._cache[key]
            result = self._forecast_uncached(at, steps)
            self._cache = {key: result}
            return result

    @torch.inference_mode()
    def _forecast_uncached(self, at, steps):
        start = at.ceil("15min")
        history, fresh, history_end = self.history(at)
        context = context_at(history, len(history))
        slots = pd.date_range(start, periods=steps, freq="15min")
        offset = int((start - timestamp(history_end)) / SLOT)
        cal = calendar(slots, np.arange(steps) + offset)
        x = np.concatenate(
            (np.repeat(cal, len(self.zones), axis=0), np.tile(context, (steps, 1))),
            axis=1,
        )
        with self._lock:
            counts = (
                self.model(
                    torch.from_numpy(x), torch.arange(len(self.zones)).repeat(steps)
                )
                .numpy()
                .reshape(steps, len(self.zones))
            )
        warnings = []
        if self.replay_retrospective:
            warnings.append(
                "Ретроспективная демонстрация: модель обучена на этом архиве; это не независимая проверка прогноза"
            )
        if self.quality_warning:
            warnings.append(self.quality_warning)
        if not fresh:
            warnings.append(
                "Нет подтверждённого полного потока за последний закрытый интервал; учитываются только доступные лаги"
            )
        if at - timestamp(self.artifact["train_end"]) > pd.Timedelta(days=28):
            warnings.append(
                "Модель обучена более 28 дней назад; нужна проверка качества и переобучение"
            )
        return {
            "slots": slots,
            "zones": self.zones,
            "counts": counts,
            "fresh_city_history": fresh,
            "history_end": history_end,
            "warnings": warnings,
        }
