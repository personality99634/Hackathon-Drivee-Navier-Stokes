"""Relative city geometry recovered from archived centre-to-centre distances.

Classical multidimensional scaling is linear algebra, not model training.
Coordinates are kilometres in an arbitrary frame, never latitude/longitude.
The source database is opened read-only; neither replay nor forecasts use the
approximated geometry for pricing, distances, or event timing.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3

import numpy as np


def zone_key(value):
    value = str(value)
    return (0, int(value)) if value.isdigit() else (1, value)


def build_layout(rows):
    pairs = {}
    for row in rows:
        a, b = str(row["zone_a"]), str(row["zone_b"])
        km = float(row["km"] if "km" in row else row["distance_km"])
        if not np.isfinite(km) or km < 0:
            raise ValueError("Некорректное расстояние между районами")
        if (a, b) in pairs and pairs[a, b] != km:
            raise ValueError("Противоречивые расстояния между районами")
        pairs[a, b] = km
    zones = sorted({z for pair in pairs for z in pair}, key=zone_key)
    if len(zones) < 2:
        raise ValueError("Для карты нужны расстояния хотя бы между двумя районами")
    if len(pairs) != len(zones) ** 2:
        raise ValueError("Таблица расстояний неполная; координаты не восстановлены")
    distances = np.array([[pairs[a, b] for b in zones] for a in zones])
    if not np.allclose(distances, distances.T, rtol=0, atol=1e-8):
        raise ValueError("Таблица расстояний несимметрична")
    if not np.allclose(np.diag(distances), 0, rtol=0, atol=1e-8):
        raise ValueError("Расстояние от района до самого себя должно быть нулевым")
    if not np.any(distances > 0):
        raise ValueError("Все расстояния равны нулю")
    squared = distances**2
    gram = -0.5 * (
        squared
        - squared.mean(axis=0)[None, :]
        - squared.mean(axis=1)[:, None]
        + squared.mean()
    )
    values, vectors = np.linalg.eigh(gram)
    indices = np.argsort(values)[::-1][:2]
    coordinates = vectors[:, indices] * np.sqrt(np.maximum(values[indices], 0))
    # A canonical sign removes arbitrary reflections between reloads.
    for axis in range(2):
        pivot = np.argmax(np.abs(coordinates[:, axis]))
        if coordinates[pivot, axis] < 0:
            coordinates[:, axis] *= -1
    error = (
        np.linalg.norm(coordinates[:, None] - coordinates[None, :], axis=2) - distances
    )
    upper = np.triu_indices(len(zones), 1)
    observed = distances[upper]
    residual = error[upper]
    signature = json.dumps(
        [(a, b, pairs[a, b]) for a in zones for b in zones], separators=(",", ":")
    )
    return {
        "version": 1,
        "method": "classical_mds_2d",
        "coordinate_system": "relative_km",
        "georeferenced": False,
        "north_known": False,
        "source_table": "zone_distances.csv → distances",
        "distance_sha256": hashlib.sha256(signature.encode()).hexdigest(),
        "zones": [
            {"zone": z, "x_km": float(x), "y_km": float(y)}
            for z, (x, y) in zip(zones, coordinates)
        ],
        "distances": {a: {b: pairs[a, b] for b in zones} for a in zones},
        "quality": {
            "mean_error_m": float(np.abs(residual).mean() * 1000),
            "max_error_m": float(np.abs(residual).max() * 1000),
            "normalized_stress": float(
                np.sqrt(np.sum(residual**2) / np.sum(observed**2))
            ),
        },
    }


def load_layout(database):
    source = Path(database).resolve()
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = [
            dict(row) for row in db.execute("SELECT zone_a,zone_b,km FROM distances")
        ]
    result = build_layout(rows)
    result["source_database"] = str(source)
    return result


def archive_for_demo(database):
    """Resolve the actual demo archive, including panels opened on a test DB."""
    with sqlite3.connect(
        Path(database).resolve().as_uri() + "?mode=ro", uri=True
    ) as db:
        row = db.execute(
            "SELECT value FROM metadata WHERE key='demo_source'"
        ).fetchone()
    if not row or not json.loads(row[0]):
        raise ValueError("В базе симуляции не указан исходный архив")
    return Path(json.loads(row[0])).resolve()


def map_routes(snapshot):
    """Only events already visible in this snapshot; no invented vehicle GPS."""
    result = []
    for order in snapshot.get("orders", []):
        result.append(
            {
                **order,
                "kind": "order",
                "label": "Открыт",
                "key": "order:" + str(order["order_id"]),
            }
        )
    for trip in snapshot.get("archive_active_trips", []):
        result.append(
            {
                **trip,
                "kind": "archive",
                "label": "CSV · поездка",
                "key": "archive:" + str(trip["order_id"]),
            }
        )
    for trip in snapshot.get("claims", []):
        if trip["status"] == "accepted":
            result.append(
                {
                    **trip,
                    "kind": "client",
                    "label": "Водитель приложения · поездка",
                    "key": "client:" + str(trip["order_id"]),
                }
            )
    return result
