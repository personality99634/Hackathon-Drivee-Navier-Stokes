from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import random
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
import pandas as pd
import torch
from torch.utils.data import DataLoader, TensorDataset

from .data import DataError, DemandPanel, HORIZONS, SLOT, load_demand, load_distances
from .model import CALENDAR_SIZE, DemandNetwork, inputs
from .observations import CONTEXT_NAMES, Observations


@dataclass
class TrainConfig:
    epochs: int = 40
    batch_size: int = 512
    learning_rate: float = 0.002
    hidden: int = 64
    patience: int = 7
    seed: int = 42
    timezone: str = "Asia/Yakutsk"
    threads: int = 2


def split_ranges(n: int) -> dict[str, tuple[int, int]]:
    train_end, val_end = int(n * 0.70), int(n * 0.85)
    ranges = {
        "train": (0, train_end),
        "validation": (train_end, val_end),
        "test": (val_end, n),
    }
    if min(end - start for start, end in ranges.values()) < HORIZONS + 4:
        raise DataError(
            "Слишком короткая история для train/validation/test; нужно хотя бы 4 дня"
        )
    return ranges


def examples(
    panel: DemandPanel,
    observations: Observations,
    distances: dict,
    start: int,
    end: int,
):
    if (end - start) * len(panel.zones) > 2_000_000:
        raise DataError(
            "Больше 2 млн обучающих примеров в разделе. Для такого объёма нужен дисковый Dataset"
        )
    xs, ys, zs, origins = [], [], [], []
    observed = 0
    for index in range(start, end - HORIZONS + 1):
        at = panel.slots[index]
        active = observations.active_drivers(at)
        # One sampled driver's view per origin. No pooling of drivers' visible orders.
        driver = active[index % len(active)] if active else None
        context = observations.features(driver, at, panel.zones, distances)
        y = panel.counts[index : index + HORIZONS].T
        valid = np.isfinite(y).all(axis=1)
        if not valid.any():
            continue
        observed += int(valid.sum()) if context[:, -1].any() else 0
        xs.append(inputs(at, context)[valid])
        ys.append(y[valid])
        zs.append(np.flatnonzero(valid))
        origins.append(np.full(valid.sum(), index, dtype=np.int64))
    if not xs:
        raise DataError("Нет полных целевых окон из четырёх 15-минутных интервалов")
    return dict(
        x=np.concatenate(xs),
        y=np.concatenate(ys),
        z=np.concatenate(zs),
        origins=np.concatenate(origins),
        context_examples=observed,
    )


def fit_baseline(panel: DemandPanel, train_end: int) -> np.ndarray:
    """Smoothed zone x weekday x hour means, fitted on TRAIN only."""
    counts = panel.counts[:train_end]
    if (np.isfinite(counts).sum(axis=0) == 0).any():
        raise DataError("Для некоторых зон нет ни одного целевого значения в train")
    zone_mean = np.nanmean(counts, axis=0)
    profile = np.zeros((len(panel.zones), 7, 24), dtype=np.float32)
    days = panel.slots[:train_end].dayofweek.to_numpy()
    hours = panel.slots[:train_end].hour.to_numpy()
    for hour in range(24):
        values = counts[hours == hour]
        n = np.isfinite(values).sum(axis=0)
        hourly = (np.nansum(values, axis=0) + 4 * zone_mean) / (n + 4)
        for day in range(7):
            values = counts[(hours == hour) & (days == day)]
            n = np.isfinite(values).sum(axis=0)
            profile[:, day, hour] = (np.nansum(values, axis=0) + 4 * hourly) / (n + 4)
    return profile


def baseline_predict(profile, slots, batch):
    result = np.empty_like(batch["y"])
    for h in range(HORIZONS):
        target = slots[batch["origins"] + h]
        result[:, h] = profile[batch["z"], target.dayofweek, target.hour]
    return result


def metrics(actual: np.ndarray, predicted: np.ndarray) -> dict:
    error = predicted.astype(np.float64) - actual
    total = float(actual.sum())
    return dict(
        mae=float(np.abs(error).mean()),
        rmse=float(np.sqrt(np.square(error).mean())),
        wape=float(np.abs(error).sum() / total) if total > 0 else None,
        mae_by_interval=[float(x) for x in np.abs(error).mean(axis=0)],
        cumulative_mae=[float(x) for x in np.abs(error.cumsum(axis=1)).mean(axis=0)],
    )


def ranking_metric(batch, prediction, zones):
    scores = []
    expected_zones = {i for i, zone in enumerate(zones) if zone != "other"}
    for origin in np.unique(batch["origins"]):
        rows = np.flatnonzero(batch["origins"] == origin)
        rows = np.array([r for r in rows if batch["z"][r] in expected_zones], dtype=int)
        if len(rows) != len(expected_zones) or not len(rows):
            continue
        k = min(3, len(rows))
        predicted_top = rows[
            np.argsort(-prediction[rows].sum(axis=1), kind="stable")[:k]
        ]
        actual = batch["y"][rows].sum(axis=1)
        ideal = np.sort(actual)[-k:].sum()
        if ideal > 0:
            scores.append(float(batch["y"][predicted_top].sum() / ideal))
    return float(np.mean(scores)) if scores else None


@torch.inference_mode()
def predict_array(model, x, zones, batch_size=4096):
    model.eval()
    values = [
        model(
            torch.from_numpy(x[i : i + batch_size]),
            torch.as_tensor(zones[i : i + batch_size], dtype=torch.long),
        ).numpy()
        for i in range(0, len(x), batch_size)
    ]
    return np.concatenate(values)


def train(data_dir: str | Path, output_dir: str | Path, config: TrainConfig) -> dict:
    if (
        config.epochs < 1
        or config.batch_size < 1
        or config.patience < 1
        or config.threads < 1
        or config.hidden < 4
    ):
        raise DataError("Некорректные параметры обучения")
    if not np.isfinite(config.learning_rate) or config.learning_rate <= 0:
        raise DataError("learning_rate должно быть положительным")
    try:
        ZoneInfo(config.timezone)
    except ZoneInfoNotFoundError as exc:
        raise DataError(f"Неизвестный часовой пояс: {config.timezone}") from exc
    output = Path(output_dir)
    if output.exists() and any(output.iterdir()):
        raise DataError(
            f"Папка модели {output} не пуста. Укажите новую папку для новой версии"
        )
    random.seed(config.seed)
    np.random.seed(config.seed)
    torch.manual_seed(config.seed)
    torch.set_num_threads(config.threads)
    panel = load_demand(data_dir)
    if len(panel.slots) < 4 * 96:
        raise DataError(
            "Для обучения и временного разделения требуется хотя бы 4 дня истории"
        )
    observations = Observations.from_directory(data_dir)
    distances = load_distances(data_dir)
    ranges = split_ranges(len(panel.slots))
    profile = fit_baseline(panel, ranges["train"][1])
    batches = {
        name: examples(panel, observations, distances, start, end)
        for name, (start, end) in ranges.items()
    }
    train_data = batches["train"]
    if set(train_data["z"].tolist()) != set(range(len(panel.zones))):
        raise DataError("Некоторые зоны не имеют полных целевых окон в train")
    model = DemandNetwork(len(panel.zones), config.hidden)
    with torch.no_grad():
        mean = float(train_data["y"].mean())
        model.network[-2].bias.fill_(float(np.log(np.expm1(min(max(mean, 0.01), 50)))))
    optimizer = torch.optim.AdamW(
        model.parameters(), lr=config.learning_rate, weight_decay=1e-4
    )
    criterion = torch.nn.PoissonNLLLoss(log_input=False)
    loader = DataLoader(
        TensorDataset(
            torch.from_numpy(train_data["x"]),
            torch.as_tensor(train_data["z"], dtype=torch.long),
            torch.from_numpy(train_data["y"]),
        ),
        batch_size=config.batch_size,
        shuffle=True,
        num_workers=0,
    )
    best, best_epoch, best_state, stale, history = float("inf"), 0, None, 0, []
    validation = batches["validation"]
    calendar_x = validation["x"].copy()
    calendar_x[:, :, CALENDAR_SIZE:] = 0
    for epoch in range(config.epochs):
        model.train()
        train_loss, count = 0.0, 0
        for x, z, y in loader:
            optimizer.zero_grad(set_to_none=True)
            loss = criterion(model(x, z), y)
            if not torch.isfinite(loss):
                raise DataError("Обучение расходится: получен нечисловой loss")
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
            optimizer.step()
            train_loss += float(loss.detach()) * len(x)
            count += len(x)
        contextual = predict_array(model, validation["x"], validation["z"])
        calendar = predict_array(model, calendar_x, validation["z"])
        score = 0.5 * (
            np.abs(contextual - validation["y"]).mean()
            + np.abs(calendar - validation["y"]).mean()
        )
        history.append(
            dict(
                epoch=epoch + 1,
                poisson_loss=train_loss / count,
                validation_mae=float(score),
            )
        )
        print(
            f"Epoch {epoch + 1}/{config.epochs}: validation MAE={score:.4f}", flush=True
        )
        if score < best - 1e-5:
            best, best_epoch, best_state, stale = (
                float(score),
                epoch + 1,
                deepcopy(model.state_dict()),
                0,
            )
        else:
            stale += 1
            if stale >= config.patience:
                break
    model.load_state_dict(best_state)
    reports = {}
    for name in ("validation", "test"):
        batch = batches[name]
        context_pred = predict_array(model, batch["x"], batch["z"])
        calendar_x = batch["x"].copy()
        calendar_x[:, :, CALENDAR_SIZE:] = 0
        calendar_pred = predict_array(model, calendar_x, batch["z"])
        base_pred = baseline_predict(profile, panel.slots, batch)
        reports[name] = {}
        for label, prediction in (
            ("neural_with_available_context", context_pred),
            ("neural_calendar_only", calendar_pred),
            ("seasonal_baseline", base_pred),
        ):
            reports[name][label] = metrics(batch["y"], prediction)
            reports[name][label]["top3_demand_capture_vs_oracle"] = ranking_metric(
                batch, prediction, panel.zones
            )
        reports[name]["examples"] = len(batch["y"])
        reports[name]["examples_with_context"] = batch["context_examples"]
    warnings = []
    if len(panel.slots) < 28 * 96:
        warnings.append(
            "История короче 28 дней; недельная сезонность может быть ненадёжной"
        )
    if not train_data["context_examples"]:
        warnings.append(
            "В train нет наблюдений водителей. Прогноз работает только по времени и зоне"
        )
    if observations.unresolved_order_ids:
        warnings.append(
            f"Нет метаданных для {observations.unresolved_order_ids} показов заказов; локальные счётчики неполны"
        )
    if (
        reports["validation"]["neural_with_available_context"]["mae"]
        >= reports["validation"]["seasonal_baseline"]["mae"]
    ):
        warnings.append(
            "Нейросеть не улучшила сезонный baseline на validation. Улучшение качества не подтверждено"
        )
    report = dict(
        config=asdict(config),
        best_epoch=best_epoch,
        history=history,
        metrics=reports,
        train_examples=len(train_data["y"]),
        train_examples_with_context=train_data["context_examples"],
        missing_target_cells=int(np.isnan(panel.counts).sum()),
        warnings=warnings,
        splits={
            name: dict(
                start=str(panel.slots[start]),
                end_exclusive=str(panel.slots[end - 1] + SLOT),
                examples=len(batches[name]["y"]),
            )
            for name, (start, end) in ranges.items()
        },
        target_sha256=hashlib.sha256(
            panel.counts.tobytes()
            + str(panel.slots[0]).encode()
            + json.dumps(panel.zones).encode()
        ).hexdigest(),
    )
    checkpoint = dict(
        format_version=1,
        state_dict=model.state_dict(),
        zones=panel.zones,
        hidden=config.hidden,
        timezone=config.timezone,
        context_trained=bool(train_data["context_examples"]),
        distances=[[a, b, v] for (a, b), v in distances.items()],
        baseline=torch.from_numpy(profile),
        data_end=str(panel.slots[-1] + SLOT),
        training_end=str(panel.slots[ranges["train"][1] - 1] + SLOT),
        validation_end=str(panel.slots[ranges["validation"][1] - 1] + SLOT),
        warnings=warnings,
        context_features=CONTEXT_NAMES,
    )
    output.mkdir(parents=True, exist_ok=True)
    temporary = output / "model.tmp"
    torch.save(checkpoint, temporary)
    temporary.replace(output / "model.pt")
    (output / "metrics.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    return report
