from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

import numpy as np
import pandas as pd

SLOT = pd.Timedelta(minutes=15)
HORIZONS = 4


class DataError(ValueError):
    """An input violates the documented data contract."""


def identifier(value: object) -> str:
    text = str(value).strip()
    if text == "other":
        return text
    if not re.fullmatch(r"\d+", text):
        raise DataError(
            f"Некорректный идентификатор: {text!r}; ожидается целое число или other"
        )
    return str(int(text))


def timestamp(value: object) -> pd.Timestamp:
    try:
        result = pd.Timestamp(value)
    except (ValueError, TypeError) as exc:
        raise DataError(f"Некорректное время: {value!r}") from exc
    if pd.isna(result) or result.tzinfo is not None:
        raise DataError(
            "Ожидается местное время без часового пояса: YYYY-MM-DD HH:MM:SS"
        )
    return result


def times(series: pd.Series, label: str) -> pd.Series:
    try:
        parsed = pd.to_datetime(series, format="%Y-%m-%d %H:%M:%S", errors="raise")
    except (ValueError, TypeError) as exc:
        raise DataError(f"{label}: ожидается YYYY-MM-DD HH:MM:SS") from exc
    if parsed.isna().any() or parsed.dt.tz is not None:
        raise DataError(f"{label}: пустое время или часовой пояс не допускаются")
    return parsed


def read_parts(
    root: str | Path, name: str, columns: list[str], *, required: bool = False
) -> pd.DataFrame:
    """Read selected columns only: outcomes never enter the feature pipeline."""
    root = Path(root)
    paths = [root] if root.is_file() and root.name == name else sorted(root.rglob(name))
    if not paths:
        if required:
            raise DataError(f"Не найден {name} в {root}")
        return pd.DataFrame(columns=columns)
    frames = []
    for path in paths:
        try:
            frame = pd.read_csv(
                path,
                usecols=columns,
                dtype=str,
                encoding="utf-8-sig",
                keep_default_na=False,
            )
        except (ValueError, pd.errors.ParserError, OSError) as exc:
            raise DataError(f"Ошибка чтения {path}: {exc}") from exc
        frames.append(frame)
    return pd.concat(frames, ignore_index=True).drop_duplicates().reset_index(drop=True)


@dataclass
class DemandPanel:
    slots: pd.DatetimeIndex
    zones: list[str]
    counts: np.ndarray  # [time, zone], NaN means unknown, never zero-filled


def load_demand(root: str | Path) -> DemandPanel:
    frame = read_parts(
        root, "zone_demand.csv", ["zone", "slot_start", "orders"], required=True
    )
    if frame.empty:
        raise DataError("zone_demand.csv пуст")
    frame["zone"] = frame.zone.map(identifier)
    frame["slot_start"] = times(frame.slot_start, "slot_start")
    if (frame.slot_start != frame.slot_start.dt.floor("15min")).any():
        raise DataError("slot_start должен совпадать с границей 15 минут")
    counts = pd.to_numeric(frame.orders, errors="coerce")
    if (~np.isfinite(counts) | (counts < 0) | (counts != np.floor(counts))).any():
        raise DataError("orders должен содержать непустые целые неотрицательные числа")
    frame["orders"] = counts
    frame = frame.drop_duplicates()
    if frame.duplicated(["slot_start", "zone"]).any():
        raise DataError("Конфликтующие строки для одной пары zone + slot_start")
    zones = sorted(
        frame.zone.unique(), key=lambda z: (z == "other", int(z) if z != "other" else 0)
    )
    slots = pd.date_range(frame.slot_start.min(), frame.slot_start.max(), freq="15min")
    if len(slots) * len(zones) > 20_000_000:
        raise DataError(
            "Слишком большая временная сетка (>20 млн ячеек). Разбейте данные или используйте отдельное хранилище"
        )
    wide = frame.pivot(index="slot_start", columns="zone", values="orders").reindex(
        index=slots, columns=zones
    )
    return DemandPanel(slots, zones, wide.to_numpy(dtype=np.float32))


def load_distances(root: str | Path) -> dict[tuple[str, str], float]:
    frame = read_parts(root, "zone_distances.csv", ["zone_a", "zone_b", "distance_km"])
    result = {}
    for row in frame.itertuples(index=False):
        a, b = identifier(row.zone_a), identifier(row.zone_b)
        try:
            distance = float(row.distance_km)
        except (ValueError, TypeError) as exc:
            raise DataError("distance_km должно быть числом") from exc
        if not np.isfinite(distance) or distance < 0 or (a == b and distance != 0):
            raise DataError("Некорректное distance_km")
        if (a, b) in result and not np.isclose(result[a, b], distance):
            raise DataError(f"Конфликт расстояний для зон {a}, {b}")
        result[a, b] = result[b, a] = distance
    return result
