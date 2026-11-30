"""Read-only CSV examples for the simulator; never manufacture order economics.

The bounded catalog is a demonstration sample, not a representative evaluation
set. Selection deliberately includes examples where the *current* price model
disagrees with the passenger. The historical recommended_price remains an input
feature and is never presented as the current AI output.
"""

from __future__ import annotations

from collections import Counter
import csv
import math
from pathlib import Path

from ..data import DataError, identifier, timestamp


NUMERIC_FIELDS = (
    "trip_distance_m",
    "trip_duration_s",
    "passenger_price",
    "recommended_price",
)


def load_archive_examples(root, zones, *, scan_limit=50000, per_group=32):
    root = Path(root).resolve() if root else None
    paths = sorted(root.rglob("orders.csv")) if root and root.is_dir() else []
    if not paths:
        raise DataError(
            "Для демонстрационных заказов нужен исходный orders.csv в папке source городской базы"
        )
    counts = Counter()
    examples = []
    seen = set()
    scanned = 0
    known = set(zones)
    for path in paths:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for line, raw in enumerate(csv.DictReader(stream), 2):
                scanned += 1
                if scanned > scan_limit:
                    break
                try:
                    row = {name: float(raw[name]) for name in NUMERIC_FIELDS}
                    row.update(
                        order_id=identifier(raw["order_id"]),
                        from_zone=identifier(raw["from_zone"]),
                        to_zone=identifier(raw["to_zone"]),
                        created_ts=str(timestamp(raw["created_ts"])),
                        passenger_id=None,
                    )
                except (KeyError, TypeError, ValueError, DataError):
                    continue
                if (
                    row["from_zone"] not in known
                    or row["to_zone"] not in known
                    or any(
                        not math.isfinite(row[name]) or row[name] < 0
                        for name in NUMERIC_FIELDS
                    )
                    or row["trip_duration_s"] <= 0
                    or row["passenger_price"] <= 0
                    or row["recommended_price"] <= 0
                    or row["order_id"] in seen
                ):
                    continue
                group = (
                    row["from_zone"],
                    row["passenger_price"] != row["recommended_price"],
                )
                if counts[group] >= per_group:
                    continue
                counts[group] += 1
                seen.add(row["order_id"])
                row["provenance"] = {
                    "source_kind": "csv_replay",
                    "source_order_id": row["order_id"],
                    "source_created_ts": raw["created_ts"],
                    "source_file": path.relative_to(root).as_posix(),
                    "source_row": line,
                    "source_recommended_price": row["recommended_price"],
                }
                examples.append(row)
        if scanned > scan_limit:
            break
    if not examples:
        raise DataError(
            "В orders.csv не найдено корректных примеров с районами текущей модели"
        )
    return examples


def select_examples(examples, assistant, profile, origin, at, *, count=8, excluded=()):
    """Choose real rows using present model output, with a bounded inference cost."""
    excluded = set(excluded)
    candidates = []
    for row in examples:
        if row["order_id"] in excluded:
            continue
        km, minutes = assistant.distance(origin, row["from_zone"], profile)
        if km is None or km > profile.max_pickup_km:
            continue
        candidates.append(
            (
                km,
                row["passenger_price"] == row["recommended_price"],
                row["order_id"],
                minutes,
                row,
            )
        )
    candidates.sort(key=lambda entry: entry[:3])
    scored = []
    for km, _, _, minutes, row in candidates[:128]:
        quote = assistant.pricing.quote(row, profile, km, minutes, at)
        amount = quote["recommended_price"]
        different = amount is not None and abs(amount - row["passenger_price"]) >= 0.01
        duration = minutes + row["trip_duration_s"] / 60
        net = (
            row["passenger_price"] * (1 - profile.commission_fraction)
            - (km + row["trip_distance_m"] / 1000) * profile.cost_per_km
        )
        profitable = (
            net > 0 and net / max(duration / 60, 1 / 60) >= profile.minimum_net_per_hour
        )
        scored.append((row, different, profitable))
    selected = []
    selected_ids = set()

    def take(predicate, limit):
        for row, different, profitable in scored:
            if len(selected) >= count or limit <= 0:
                break
            if row["order_id"] not in selected_ids and predicate(different, profitable):
                selected.append(row)
                selected_ids.add(row["order_id"])
                limit -= 1

    # Include genuine disagreements and a useful comparison/low-income example
    # when the archive and model actually provide them. No prices are altered.
    take(lambda different, profitable: different, 4)
    take(lambda different, profitable: not different and profitable, 2)
    take(lambda different, profitable: not profitable, 2)
    take(lambda different, profitable: different, count)
    take(lambda different, profitable: True, count)
    if not selected:
        # A remote driver still sees archive orders; no fictional relocation.
        selected = [row for row in examples if row["order_id"] not in excluded][:count]
    return selected
