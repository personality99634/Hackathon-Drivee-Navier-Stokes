from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from .data import DataError, SLOT


def generate(output: str | Path, *, days=35, zones=6, seed=42):
    """Synthetic integration fixture, NOT evidence of quality on real operations."""
    if days < 4 or zones < 2 or days > 180 or zones > 50:
        raise DataError("Для демо: 4–180 дней и 2–50 зон")
    output = Path(output)
    if output.exists() and any(output.iterdir()):
        raise DataError("Папка демо не пуста; укажите новую папку")
    output.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    slots = pd.date_range("2026-10-01", periods=days * 96, freq=SLOT)
    demand, orders, feeds, notifications = [], [], [], []
    recent = []
    order_id = 0
    pulse = np.zeros(zones)
    for index, slot in enumerate(slots):
        recent = [order for order in recent if order["created_ts"] >= slot - SLOT]
        hour = slot.hour + slot.minute / 60
        pulse = 0.93 * pulse + rng.normal(0, 0.15, zones)
        for zone in range(1, zones + 1):
            peak = 8 if zone % 2 else 18
            rate = 2.0 + zone * 0.5 + 7 * np.exp(-(((hour - peak) / 2.5) ** 2))
            rate *= (1.15 if slot.dayofweek >= 5 else 1.0) * np.exp(pulse[zone - 1])
            count = int(rng.poisson(rate))
            price = 150 + zone * 20
            demand.append(
                dict(
                    zone=zone,
                    slot_start=slot,
                    orders=count,
                    rides=int(count * 0.8),
                    cancelled_no_driver=int(count * 0.2),
                    avg_passenger_price=price if count else "",
                    drivers_in_feed=zone + 2,
                    drivers_with_bids=zone,
                )
            )
            for _ in range(count):
                order_id += 1
                created = slot + pd.Timedelta(seconds=int(rng.integers(0, 650)))
                record = dict(
                    order_id=order_id,
                    created_ts=created,
                    from_zone=zone,
                    to_zone=int(rng.integers(1, zones + 1)),
                    trip_distance_m=3000,
                    trip_duration_s=600,
                    passenger_price=price,
                    recommended_price=price,
                    status="done",
                    final_price=price,
                    cancel_ts="",
                )
                orders.append(record)
                recent.append(record)
        for driver in (1, 2):
            current_zone = 1 + ((index // 8 + driver - 1) % zones)
            when = slot + pd.Timedelta(minutes=12)
            visible = [
                order
                for order in recent
                if abs(order["from_zone"] - current_zone) <= 1
                and order["created_ts"] <= when
                and rng.random() < 0.65
            ]
            shift_id = driver * 1000 + index // 96
            feeds.append(
                dict(
                    shift_id=shift_id,
                    driver_id=driver,
                    ts=when,
                    driver_zone=current_zone,
                    radius_m=4000,
                    order_ids=";".join(str(o["order_id"]) for o in visible),
                    pickup_m=";".join(
                        str(500 + abs(o["from_zone"] - current_zone) * 1500)
                        for o in visible
                    ),
                )
            )
            if visible and index % 4 == 0:
                order = visible[0]
                for wave in (1, 2):
                    notifications.append(
                        dict(
                            shift_id=shift_id,
                            driver_id=driver,
                            order_id=order["order_id"],
                            sent_ts=when + pd.Timedelta(seconds=wave * 15),
                            reaction_ts="",
                            status="forward",
                            driver_zone=current_zone,
                            price=order["passenger_price"],
                            pickup_m=1200,
                            wave=wave,
                        )
                    )
    distances = [
        dict(zone_a=a, zone_b=b, distance_km=abs(a - b) * 2.0)
        for a in range(1, zones + 1)
        for b in range(a, zones + 1)
    ]
    for name, records in (
        ("zone_demand", demand),
        ("orders", orders),
        ("feed_snapshots", feeds),
        ("smart_notifications", notifications),
        ("zone_distances", distances),
    ):
        pd.DataFrame(records).to_csv(
            output / f"{name}.csv", index=False, date_format="%Y-%m-%d %H:%M:%S"
        )
    # Outcomes are unnecessary for demand forecasting. Include header-only tables to show the contract.
    pd.DataFrame(
        columns=[
            "shift_id",
            "driver_id",
            "shift_start",
            "shift_end",
            "rides",
            "earnings",
        ]
    ).to_csv(output / "shifts.csv", index=False)
    pd.DataFrame(
        columns=[
            "order_id",
            "driver_id",
            "shift_id",
            "bid_ts",
            "source",
            "bid_price",
            "pickup_m",
            "pickup_s",
            "outcome",
            "accept_ts",
            "done_ts",
        ]
    ).to_csv(output / "bids.csv", index=False)
    (output / "DEMO.json").write_text(
        json.dumps(
            dict(
                synthetic=True,
                seed=seed,
                days=days,
                zones=zones,
                forecast_as_of=str(slots[-1] + SLOT),
            ),
            indent=2,
        ),
        encoding="utf-8",
    )
