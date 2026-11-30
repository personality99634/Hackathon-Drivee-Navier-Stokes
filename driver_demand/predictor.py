from __future__ import annotations

from datetime import datetime
import math
from pathlib import Path
import re
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import torch

from .data import DataError, HORIZONS, SLOT, timestamp
from .model import DemandNetwork, inputs
from .observations import CONTEXT_NAMES, Observations


def parse_query(text: str) -> int:
    normalized = text.lower().replace("ё", "е").strip()
    if not normalized or len(normalized) > 1000:
        raise DataError("Запрос должен содержать от 1 до 1000 символов")
    if not any(word in normalized for word in ("спрос", "заказ", "район", "зон")):
        raise DataError(
            "Поддерживается запрос прогноза, например: Где ожидается спрос на ближайшие 30 минут?"
        )
    for word, number in (
        ("пятнадцать", "15"),
        ("тридцать", "30"),
        ("сорок пять", "45"),
        ("шестьдесят", "60"),
        ("один", "1"),
        ("два", "2"),
        ("три", "3"),
    ):
        normalized = re.sub(rf"\b{word}\b", number, normalized)
    if re.search(r"секунд|завтра|послезавтра|недел|сутк|полтора|дня|дней", normalized):
        raise DataError("Поддерживается прогноз на ближайшие 15, 30, 45 или 60 минут")
    minute_values = re.findall(r"(?<![\d.,-])(\d+)\s*мин", normalized)
    hour_values = re.findall(r"(?<![\d.,-])(\d+)\s*час", normalized)
    if len(minute_values) + len(hour_values) > 1:
        raise DataError("Укажите один горизонт: 15, 30, 45 или 60 минут")
    if minute_values:
        minutes = int(minute_values[0])
    elif hour_values:
        minutes = int(hour_values[0]) * 60
    elif "полчаса" in normalized:
        minutes = 30
    elif re.search(r"\bчас\b", normalized):
        minutes = 60
    elif "мин" in normalized or "час" in normalized:
        raise DataError("Укажите горизонт числом: 15, 30, 45 или 60 минут")
    else:
        minutes = 60
    if minutes not in (15, 30, 45, 60):
        raise DataError("Поддерживаются только горизонты 15, 30, 45 и 60 минут")
    return minutes


class Predictor:
    def __init__(self, model_path: str | Path, *, threads: int = 2):
        path = Path(model_path)
        path = path / "model.pt" if path.is_dir() else path
        if not path.exists():
            raise DataError(f"Модель не найдена: {path}. Сначала выполните train")
        torch.set_num_threads(threads)
        artifact = torch.load(path, map_location="cpu", weights_only=True)
        if (
            artifact.get("format_version") != 1
            or artifact.get("context_features") != CONTEXT_NAMES
        ):
            raise DataError("Несовместимая версия модели или признаков")
        self.artifact = artifact
        self.zones = artifact["zones"]
        self.model = DemandNetwork(len(self.zones), artifact["hidden"])
        self.model.load_state_dict(artifact["state_dict"])
        self.model.eval()
        self.distances = {(a, b): distance for a, b, distance in artifact["distances"]}
        self.timezone = ZoneInfo(artifact["timezone"])

    @torch.inference_mode()
    def forecast(
        self,
        *,
        text="Где ожидается спрос на ближайшие 60 минут?",
        as_of=None,
        observations: Observations | None = None,
        driver_id: str | None = None,
        top_k=3,
        method="neural",
    ) -> dict:
        if not 1 <= top_k <= 20:
            raise DataError("top_k должно быть от 1 до 20")
        if method not in ("neural", "seasonal_baseline"):
            raise DataError("method: neural или seasonal_baseline")
        minutes = parse_query(text)
        at = (
            timestamp(as_of)
            if as_of is not None
            else pd.Timestamp(datetime.now(self.timezone).replace(tzinfo=None))
        )
        start = at.ceil("15min")
        if at < timestamp(self.artifact["validation_end"]):
            raise DataError(
                "Модель выбрана с использованием более поздней validation. Для исторической проверки обучите её только на прошлом"
            )
        observations = observations or Observations.empty()
        if observations.drivers and driver_id is None:
            raise DataError(
                "Для наблюдений необходимо указать driver_id; данные разных водителей не объединяются"
            )
        context = observations.features(driver_id, at, self.zones, self.distances)
        warnings = list(self.artifact["warnings"])
        if not self.artifact["context_trained"]:
            if context[:, -1].any():
                warnings.append(
                    "Наблюдения не использованы: модель обучена без лент водителей"
                )
            context[:] = 0
        has_context = bool(context[:, -1].any()) and method == "neural"
        if not has_context:
            warnings.append(
                "Прогноз основан на исторической сезонности; свежие локальные наблюдения не используются"
            )
        if observations.unresolved_order_ids:
            warnings.append(
                "У части показанных заказов нет метаданных; признаки наблюдений неполны"
            )
        if start != at:
            warnings.append(
                "Прогноз начинается со следующей границы 15 минут; текущий неполный интервал не включён"
            )
        if at - timestamp(self.artifact["training_end"]) > pd.Timedelta(days=28):
            warnings.append(
                "Обучающая история старше 28 дней. Проверьте дрейф и переобучите модель"
            )
        if method == "neural":
            prediction = self.model(
                torch.from_numpy(inputs(start, context)), torch.arange(len(self.zones))
            ).numpy()
        else:
            slots = pd.date_range(start, periods=HORIZONS, freq=SLOT)
            profile = self.artifact["baseline"].numpy()
            prediction = np.stack(
                [profile[:, t.dayofweek, t.hour] for t in slots], axis=1
            )
        if not np.isfinite(prediction).all() or (prediction < 0).any():
            raise DataError("Модель вернула некорректный прогноз")
        steps = minutes // 15
        totals = prediction[:, :steps].sum(axis=1)
        ranked = sorted(
            (i for i, zone in enumerate(self.zones) if zone != "other"),
            key=lambda i: (-float(totals[i]), i),
        )
        ranks = {index: rank + 1 for rank, index in enumerate(ranked)}
        high_count = max(1, math.ceil(len(ranked) * 0.2))
        rows = [
            dict(
                zone=zone,
                expected_orders=round(float(totals[i]), 3),
                expected_orders_by_15min=[
                    round(float(v), 3) for v in prediction[i, :steps]
                ],
                rank=ranks.get(i),
                high_demand=bool(
                    ranks.get(i, math.inf) <= high_count and totals[i] > 0
                ),
            )
            for i, zone in enumerate(self.zones)
        ]
        rows.sort(key=lambda row: row["rank"] if row["rank"] is not None else math.inf)
        top = [row for row in rows if row["rank"] is not None][:top_k]
        end = start + pd.Timedelta(minutes=minutes)
        details = "; ".join(
            f"зона {row['zone']} — около {round(row['expected_orders'])} заказов"
            for row in top
        )
        if details:
            spoken = f"С {start:%H:%M} до {end:%H:%M} наибольшее ожидаемое число заказов: {details}. Это прогноз общего спроса по районам."
        else:
            spoken = "В модели нет отдельных районов для сравнения."
        if not has_context:
            spoken += " Свежие наблюдения водителя не используются."
        return dict(
            as_of=str(at),
            timezone=str(self.timezone),
            forecast_start=str(start),
            forecast_end=str(end),
            horizon_minutes=minutes,
            interval_minutes=15,
            interval_starts=[str(start + h * SLOT) for h in range(steps)],
            method=method,
            context_used=has_context,
            training_end=self.artifact["training_end"],
            high_demand_definition="Первые 20% отдельных зон по ожидаемому числу заказов за выбранный горизонт",
            zones=rows,
            top_zones=top,
            speech_text=spoken,
            warnings=list(dict.fromkeys(warnings)),
        )
