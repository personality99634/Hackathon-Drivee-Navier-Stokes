from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

from .data import DataError, identifier, read_parts, times, timestamp

ORDER_COLUMNS = ["order_id", "created_ts", "from_zone"]
FEED_COLUMNS = ["driver_id", "ts", "driver_zone", "radius_m", "order_ids"]
NOTIFICATION_COLUMNS = ["driver_id", "sent_ts", "order_id", "driver_zone"]
CONTEXT_NAMES = [
    "seen_15m",
    "seen_60m",
    "notified_15m",
    "notified_60m",
    "last_feed_zone_orders",
    "last_feed_total_orders",
    "feed_age_minutes",
    "feed_radius_km",
    "distance_km",
    "distance_known",
    "same_zone",
    "has_feed",
    "has_notifications",
    "has_context",
]


def _frame(records: list[dict], columns: list[str]) -> pd.DataFrame:
    if not records:
        return pd.DataFrame(columns=columns)
    result = pd.DataFrame(records)
    missing = set(columns) - set(result.columns)
    if missing:
        raise DataError(
            f"В наблюдениях отсутствуют колонки: {', '.join(sorted(missing))}"
        )
    # Only fields available at observation time. Ignore final prices, statuses, etc.
    return (
        result[columns].fillna("").astype(str).drop_duplicates().reset_index(drop=True)
    )


class Observations:
    """Event-time, per-driver views. Never treats unseen orders as observed zeros."""

    def __init__(
        self, orders: pd.DataFrame, feeds: pd.DataFrame, notifications: pd.DataFrame
    ):
        self.feeds: dict[str, list[dict]] = defaultdict(list)
        self.events: dict[str, list[tuple]] = defaultdict(list)
        self.seen: dict[str, list[tuple]] = defaultdict(list)
        self.notified: dict[str, list[tuple]] = defaultdict(list)
        self.unresolved_order_ids = 0
        metadata = {}
        if not orders.empty:
            orders = orders.copy()
            orders["created_ts"] = times(orders.created_ts, "orders.created_ts")
            for row in orders.itertuples(index=False):
                key = identifier(row.order_id)
                value = (row.created_ts, identifier(row.from_zone))
                if key in metadata and metadata[key] != value:
                    raise DataError(f"Конфликт метаданных заказа {key}")
                metadata[key] = value

        def observe(driver, order, when, notification=False):
            order = identifier(order)
            if order not in metadata:
                self.unresolved_order_ids += 1
                return
            created, zone = metadata[order]
            if created > when:
                raise DataError(f"Заказ {order} показан раньше created_ts")
            self.seen[driver].append((when, zone, order))
            if notification:
                self.notified[driver].append((when, zone, order))

        feed_keys = {}
        if not feeds.empty:
            feeds = feeds.copy()
            feeds["ts"] = times(feeds.ts, "feed_snapshots.ts")
            for row in feeds.itertuples(index=False):
                driver = identifier(row.driver_id)
                zone = identifier(row.driver_zone) if row.driver_zone else None
                try:
                    radius = float(row.radius_m)
                except (ValueError, TypeError) as exc:
                    raise DataError("radius_m должно быть числом") from exc
                if not np.isfinite(radius) or radius < 0:
                    raise DataError("radius_m должно быть неотрицательным")
                ids = tuple(
                    dict.fromkeys(
                        identifier(x) for x in row.order_ids.split(";") if x.strip()
                    )
                )
                key, signature = (driver, row.ts), (zone, radius, ids)
                if key in feed_keys:
                    if feed_keys[key] != signature:
                        raise DataError(
                            f"Конфликт снимков ленты водителя {driver} в {row.ts}"
                        )
                    continue
                feed_keys[key] = signature
                zone_counts = defaultdict(int)
                for order in ids:
                    observe(driver, order, row.ts)
                    if order in metadata:
                        zone_counts[metadata[order][1]] += 1
                self.feeds[driver].append(
                    dict(
                        ts=row.ts,
                        zone=zone,
                        radius=radius,
                        counts=dict(zone_counts),
                        total=len(ids),
                    )
                )
                self.events[driver].append((row.ts, zone))
        if not notifications.empty:
            notifications = notifications.copy()
            notifications["sent_ts"] = times(
                notifications.sent_ts, "smart_notifications.sent_ts"
            )
            for row in notifications.itertuples(index=False):
                driver = identifier(row.driver_id)
                zone = identifier(row.driver_zone) if row.driver_zone else None
                observe(driver, row.order_id, row.sent_ts, notification=True)
                self.events[driver].append((row.sent_ts, zone))
        for values in self.seen.values():
            values.sort()
        for values in self.notified.values():
            values.sort()
        for values in self.feeds.values():
            values.sort(key=lambda x: x["ts"])
        for values in self.events.values():
            values.sort(key=lambda x: x[0])
        self.drivers = sorted(self.events)
        self._times = {
            name: {
                d: [r["ts"] if name == "feeds" else r[0] for r in rows]
                for d, rows in getattr(self, name).items()
            }
            for name in ("feeds", "events", "seen", "notified")
        }

    @classmethod
    def empty(cls):
        return cls.from_records({})

    @classmethod
    def from_records(cls, payload: dict):
        return cls(
            _frame(payload.get("orders", []), ORDER_COLUMNS),
            _frame(payload.get("feed_snapshots", []), FEED_COLUMNS),
            _frame(payload.get("smart_notifications", []), NOTIFICATION_COLUMNS),
        )

    @classmethod
    def from_directory(cls, root: str | Path):
        return cls(
            read_parts(root, "orders.csv", ORDER_COLUMNS),
            read_parts(root, "feed_snapshots.csv", FEED_COLUMNS),
            read_parts(root, "smart_notifications.csv", NOTIFICATION_COLUMNS),
        )

    def active_drivers(self, at: pd.Timestamp) -> list[str]:
        cutoff = at - pd.Timedelta(minutes=60)
        return [
            driver
            for driver in self.drivers
            if bisect_left(self._times["events"][driver], cutoff)
            < bisect_left(self._times["events"][driver], at)
        ]

    def features(
        self, driver: str | None, at, zones: list[str], distances: dict
    ) -> np.ndarray:
        result = np.zeros((len(zones), len(CONTEXT_NAMES)), dtype=np.float32)
        if driver is None:
            return result
        at = timestamp(at)
        driver = identifier(driver)
        lookup = {zone: i for i, zone in enumerate(zones)}
        cutoff = at - pd.Timedelta(minutes=60)
        recent = at - pd.Timedelta(minutes=15)
        event_times = self._times["events"].get(driver, [])
        end = bisect_left(event_times, at)
        start = bisect_left(event_times, cutoff)
        if end == start:
            return result
        result[:, 13] = 1
        driver_zone = self.events[driver][end - 1][1]
        for zone, index in lookup.items():
            distance = (
                0.0 if driver_zone == zone else distances.get((driver_zone, zone))
            )
            if distance is not None:
                result[index, 8:10] = [distance, 1]
            result[index, 10] = float(driver_zone == zone)
        for name, offset in (("seen", 0), ("notified", 2)):
            event_times = self._times[name].get(driver, [])
            lo, hi = bisect_left(event_times, cutoff), bisect_left(event_times, at)
            # Deduplicate WITHIN each lookback window, not over all driver history.
            # Thus a rolling 60-minute payload has the same features as the full archive.
            window_orders = {}
            recent_orders = {}
            for when, zone, order in getattr(self, name).get(driver, [])[lo:hi]:
                window_orders[order] = zone
                if when >= recent:
                    recent_orders[order] = zone
            for mapping, column in (
                (window_orders, offset + 1),
                (recent_orders, offset),
            ):
                for zone in mapping.values():
                    if zone in lookup:
                        result[lookup[zone], column] += 1
            if name == "notified" and hi > lo:
                result[:, 12] = 1
        feed_times = self._times["feeds"].get(driver, [])
        index = bisect_left(feed_times, at) - 1
        if index >= 0:
            feed = self.feeds[driver][index]
            if feed["ts"] >= cutoff:
                result[:, 5:8] = [
                    feed["total"],
                    (at - feed["ts"]).total_seconds() / 60,
                    feed["radius"] / 1000,
                ]
                result[:, 11] = 1
                for zone, count in feed["counts"].items():
                    if zone in lookup:
                        result[lookup[zone], 4] = count
        result[:, :9] = np.log1p(result[:, :9])
        return result
