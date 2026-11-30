from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from ..data import DataError, SLOT, load_demand, load_distances
from .storage import Store, dumps


def chunks(root, name, columns, size=25000):
    paths = sorted(Path(root).rglob(name))
    if not paths:
        raise DataError(f"Не найден {name}")
    for path in paths:
        for frame in pd.read_csv(
            path,
            usecols=columns,
            dtype=str,
            keep_default_na=False,
            chunksize=size,
            encoding="utf-8-sig",
        ):
            yield frame


def import_city(root, database):
    """Bounded-memory import. Original files are never changed."""
    store = Store(database)
    if store.rows("SELECT COUNT(*) AS n FROM orders")[0]["n"]:
        raise DataError(
            "Для импорта укажите новую базу; существующие городские данные не перезаписываются"
        )
    store.set_metadata("import_status", "running")
    counts = {}
    try:
        panel = load_demand(root)
        distances = load_distances(root)
        with store.connect() as db:
            db.executemany(
                "INSERT INTO distances VALUES(?,?,?)",
                [(a, b, d) for (a, b), d in distances.items()],
            )
        order_columns = [
            "order_id",
            "created_ts",
            "from_zone",
            "to_zone",
            "trip_distance_m",
            "trip_duration_s",
            "passenger_price",
            "recommended_price",
            "status",
            "final_price",
            "cancel_ts",
        ]
        counts["orders"] = 0
        counts["recommended_price_missing"] = 0
        for frame in chunks(root, "orders.csv", order_columns):
            numeric = [
                "trip_distance_m",
                "trip_duration_s",
                "passenger_price",
                "recommended_price",
            ]
            for name in numeric:
                frame[name] = pd.to_numeric(frame[name], errors="raise")
                if name == "recommended_price":
                    counts["recommended_price_missing"] += int(frame[name].isna().sum())
                    frame[name] = frame[name].fillna(frame["passenger_price"])
                if (~np.isfinite(frame[name]) | (frame[name] < 0)).any():
                    raise DataError(f"Некорректное {name}")
            records = [
                (
                    r.order_id,
                    r.created_ts,
                    r.from_zone,
                    r.to_zone,
                    float(r.trip_distance_m),
                    max(1, float(r.trip_duration_s)),
                    float(r.passenger_price),
                    float(r.recommended_price),
                    None,
                    "completed" if r.status == "done" else "cancelled",
                    float(r.final_price) if r.final_price else None,
                    None,
                    r.cancel_ts or None,
                    1,
                )
                for r in frame.itertuples(index=False)
            ]
            with store.connect() as db:
                db.executemany(
                    "INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", records
                )
            counts["orders"] += len(records)
            if counts["orders"] % 250000 == 0:
                print(f"Imported orders: {counts['orders']}", flush=True)
        print("Verifying city coverage and rebuilding zero-demand slots", flush=True)
        with store.connect() as db:
            grouped = pd.read_sql_query(
                """SELECT substr(created_ts,1,14)||printf('%02d',CAST(substr(created_ts,15,2) AS INTEGER)/15*15)||':00' AS slot_start,
                                          from_zone AS zone,COUNT(*) AS orders FROM orders GROUP BY slot_start,zone""",
                db,
            )
        grouped["slot_start"] = pd.to_datetime(grouped.slot_start)
        wide = (
            grouped.pivot(index="slot_start", columns="zone", values="orders")
            .reindex(index=panel.slots, columns=panel.zones)
            .fillna(0)
        )
        actual = wide.to_numpy()
        known = np.isfinite(panel.counts)
        if (actual[known] != panel.counts[known]).any() or int(actual.sum()) != counts[
            "orders"
        ]:
            raise DataError(
                "orders.csv не совпадает со сводкой спроса или её периодом; покрытие не подтверждено"
            )
        counts["restored_zero_slots"] = int((~known).sum())
        if (actual[~known] != 0).any():
            raise DataError("В отсутствующих целевых интервалах найдены заказы")
        with store.connect() as db:
            db.executemany(
                "INSERT INTO zone_slots(slot_start,zone,orders) VALUES(?,?,?)",
                [
                    (str(slot), zone, int(actual[t, z]))
                    for t, slot in enumerate(panel.slots)
                    for z, zone in enumerate(panel.zones)
                ],
            )
        for frame in chunks(
            root,
            "zone_demand.csv",
            ["slot_start", "zone", "rides", "avg_passenger_price", "drivers_with_bids"],
        ):
            with store.connect() as db:
                db.executemany(
                    "UPDATE zone_slots SET rides=?,avg_passenger_price=?,drivers_with_bids=? WHERE slot_start=? AND zone=?",
                    [
                        (
                            int(r.rides) if r.rides else None,
                            (
                                float(r.avg_passenger_price)
                                if r.avg_passenger_price
                                else None
                            ),
                            int(r.drivers_with_bids) if r.drivers_with_bids else None,
                            r.slot_start,
                            r.zone,
                        )
                        for r in frame.itertuples(index=False)
                    ],
                )
        bid_columns = [
            "order_id",
            "driver_id",
            "bid_ts",
            "bid_price",
            "pickup_m",
            "pickup_s",
            "source",
            "outcome",
            "accept_ts",
            "done_ts",
            "shift_id",
        ]
        counts["bids"] = 0
        counts["bids_without_pickup"] = 0
        for frame in chunks(root, "bids.csv", bid_columns):
            counts["bids_without_pickup"] += int(
                ((frame.pickup_m == "") | (frame.pickup_s == "")).sum()
            )
            records = [
                (
                    r.order_id,
                    r.driver_id,
                    r.bid_ts,
                    float(r.bid_price),
                    float(r.pickup_m) if r.pickup_m else None,
                    float(r.pickup_s) if r.pickup_s else None,
                    r.source,
                    r.outcome,
                    r.accept_ts or None,
                    r.done_ts or None,
                    r.done_ts or r.accept_ts or None,
                    r.shift_id,
                )
                for r in frame.itertuples(index=False)
            ]
            with store.connect() as db:
                db.executemany(
                    "INSERT INTO bids VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", records
                )
            counts["bids"] += len(records)
        print(f"Imported bids: {counts['bids']}", flush=True)
        with store.connect() as db:
            db.execute(
                """UPDATE bids SET resolved_ts=(SELECT MIN(b.accept_ts) FROM bids b WHERE b.order_id=bids.order_id AND b.accept_ts>=bids.bid_ts)
                       WHERE resolved_ts IS NULL AND outcome IN ('decline','outbid')"""
            )
            db.execute(
                """INSERT INTO trips SELECT b.order_id,b.driver_id,COALESCE(b.accept_ts,b.bid_ts),b.done_ts,
                       b.bid_price,o.trip_distance_m/1000.0,b.pickup_m/1000.0,NULL,1 FROM bids b JOIN orders o ON o.order_id=b.order_id
                       WHERE b.outcome='done' AND b.done_ts IS NOT NULL"""
            )
        shift_columns = [
            "shift_id",
            "driver_id",
            "shift_start",
            "shift_end",
            "rides",
            "earnings",
        ]
        counts["shifts"] = 0
        for frame in chunks(root, "shifts.csv", shift_columns):
            with store.connect() as db:
                db.executemany(
                    "INSERT INTO shifts VALUES(?,?,?,?,?,?)",
                    [
                        (
                            r.shift_id,
                            r.driver_id,
                            r.shift_start,
                            r.shift_end,
                            int(r.rides),
                            float(r.earnings),
                        )
                        for r in frame.itertuples(index=False)
                    ],
                )
            counts["shifts"] += len(frame)
        store.add_coverage(panel.slots[0], panel.slots[-1] + SLOT)
        store.set_metadata("archive_end", str(panel.slots[-1] + SLOT))
        store.set_metadata("zones", panel.zones)
        store.set_metadata("source", str(Path(root).resolve()))
        store.set_metadata("import_counts", counts)
        store.set_metadata("import_status", "complete")
        print(json.dumps(counts, ensure_ascii=False), flush=True)
        return counts
    except Exception:
        store.set_metadata("import_status", "failed")
        raise
