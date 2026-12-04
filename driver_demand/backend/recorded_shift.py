"""Causal, fixed-speed playback of four recorded shift CSV files.

Outcome columns in the full training archive are never projected into this
reader. Driver interventions and acknowledged speech have separate ledgers;
neither changes what the recorded city shows. The public snapshot contains only
events already observed at its clock instant, never later archive rows.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from types import MappingProxyType
from typing import Callable
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..nearby import nearby_zones


class RecordedShiftError(ValueError):
    pass


_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_CSV_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?$")
_FEED_FIELDS = ("shift_id", "driver_id", "ts", "driver_zone", "radius_m", "order_ids", "pickup_m")
_NOTICE_FIELDS = ("shift_id", "driver_id", "order_id", "sent_ts", "driver_zone", "price", "pickup_m", "wave")
_ORDER_FIELDS = ("order_id", "created_ts", "from_zone", "to_zone", "trip_distance_m", "trip_duration_s", "passenger_price", "recommended_price")
_DISTANCE_FIELDS = ("zone_a", "zone_b", "distance_km")


def _identifier(value, label="ID"):
    if not isinstance(value, str) or not _ID.fullmatch(value.strip()):
        raise RecordedShiftError(f"Некорректный {label}: нужен строковый идентификатор")
    return value.strip()


def _number(value, label, *, positive=False):
    if isinstance(value, bool):
        raise RecordedShiftError(f"Некорректное число {label}")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RecordedShiftError(f"Некорректное число {label}") from exc
    if not math.isfinite(number) or number < 0 or positive and number == 0:
        raise RecordedShiftError(f"Недопустимое значение {label}")
    return number


def _csv_time(value, label="ts"):
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            raise RecordedShiftError(f"{label}: архивное время должно быть без часового пояса")
        return value
    if not isinstance(value, str) or not _CSV_TIME.fullmatch(value.strip()):
        raise RecordedShiftError(f"{label}: ожидается YYYY-MM-DD HH:MM:SS[.mmm]")
    try:
        return datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise RecordedShiftError(f"Некорректная дата {label}") from exc


def _real_time(value):
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise RecordedShiftError("real_ts: нужна дата ISO 8601 с часовым поясом") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise RecordedShiftError("real_ts: нужен явный часовой пояс")
    return parsed.astimezone(timezone.utc)


def _stamp(value):
    return value.isoformat(sep=" ", timespec="milliseconds")


def _utc_stamp(value):
    return _real_time(value).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _utc_now():
    return datetime.now(timezone.utc)


def _projected_rows(path, fields, *, shift_id=None):
    """Stream only whitelisted columns; ignore outcome values, including malformed ones."""
    try:
        stream = path.open("r", encoding="utf-8-sig", newline="")
    except OSError as exc:
        raise RecordedShiftError(f"Не удалось открыть {path.name}") from exc
    with stream:
        reader = csv.reader(stream, strict=True)
        try:
            header = next(reader)
            if len(set(header)) != len(header) or not set(fields).issubset(header):
                raise RecordedShiftError(f"Некорректные столбцы {path.name}; нужны: {', '.join(fields)}")
            indexes = [header.index(field) for field in fields]
            shift_index = header.index("shift_id") if "shift_id" in fields else None
            for line, row in enumerate(reader, 2):
                if not row:
                    continue
                if len(row) != len(header):
                    raise RecordedShiftError(f"{path.name}:{line}: число значений не совпадает с заголовком")
                if shift_id is not None and row[shift_index].strip() != shift_id:
                    continue
                yield dict(zip(fields, (row[index] for index in indexes)))
        except (csv.Error, StopIteration, UnicodeError) as exc:
            raise RecordedShiftError(f"Некорректный CSV {path.name}") from exc


@dataclass(frozen=True)
class _Feed:
    at: datetime
    zone: str
    radius: float
    pairs: tuple[tuple[str, float], ...]


@dataclass(frozen=True)
class _Notice:
    at: datetime
    zone: str
    order_id: str
    price: float
    pickup: float
    wave: int
    event_id: str


class RecordedShift:
    """Private immutable recording. Pass snapshots, not this object, to models."""

    @classmethod
    def from_folder(cls, folder, shift_id=None):
        folder = Path(folder).resolve()
        selected = _identifier(shift_id, "shift_id") if shift_id is not None else None
        drivers, feeds, notices = set(), {}, {}
        history_feed, history_notice = [], []
        referenced, first_seen = set(), {}

        def select(row):
            nonlocal selected
            value = _identifier(row["shift_id"], "shift_id")
            if selected is None:
                selected = value
            elif shift_id is None and selected != value:
                raise RecordedShiftError("В папке несколько смен: укажите shift_id явно")
            drivers.add(_identifier(row["driver_id"], "driver_id"))
            if len(drivers) > 1:
                raise RecordedShiftError("Одна смена содержит несколько driver_id")

        def observed(order_id, at):
            referenced.add(order_id)
            first_seen[order_id] = min(first_seen.get(order_id, at), at)

        for row in _projected_rows(folder / "feed_snapshots.csv", _FEED_FIELDS, shift_id=selected if shift_id is not None else None):
            select(row)
            at = _csv_time(row["ts"])
            ids, pickups = row["order_ids"].strip(), row["pickup_m"].strip()
            if bool(ids) != bool(pickups):
                raise RecordedShiftError("order_ids и pickup_m должны быть парными массивами")
            pairs = ()
            if ids:
                keys, values = ids.split(";"), pickups.split(";")
                if len(keys) != len(values):
                    raise RecordedShiftError("Длины order_ids и pickup_m не совпадают")
                pairs = tuple((_identifier(key, "order_id"), _number(value, "pickup_m")) for key, value in zip(keys, values))
                if len({key for key, _ in pairs}) != len(pairs):
                    raise RecordedShiftError("Заказ повторяется внутри одного снимка ленты")
            event = _Feed(at, _identifier(row["driver_zone"], "driver_zone"), _number(row["radius_m"], "radius_m"), pairs)
            previous = feeds.get(at)
            # The archive occasionally records a radius adjustment at the same
            # second. Preserve its final CSV value if the visible list and zone
            # are identical; conflicting order snapshots remain ambiguous.
            if previous is not None and (previous.zone != event.zone or previous.pairs != event.pairs):
                raise RecordedShiftError("Разные снимки ленты имеют одинаковое время")
            feeds[at] = event
            history_feed.append((at, len(pairs)))
            for order_id, _ in pairs:
                observed(order_id, at)
        for row in _projected_rows(folder / "smart_notifications.csv", _NOTICE_FIELDS, shift_id=selected if shift_id is not None else None):
            select(row)
            at = _csv_time(row["sent_ts"], "sent_ts")
            order_id = _identifier(row["order_id"], "order_id")
            if not re.fullmatch(r"\d+", row["wave"].strip()):
                raise RecordedShiftError("wave должен быть неотрицательным целым числом")
            wave = int(row["wave"])
            key = (at, order_id, wave)
            identity = json.dumps([selected, _stamp(at), order_id, wave], ensure_ascii=False)
            event = _Notice(at, _identifier(row["driver_zone"], "driver_zone"), order_id,
                            _number(row["price"], "price", positive=True), _number(row["pickup_m"], "pickup_m"), wave,
                            "recorded-" + hashlib.sha256(identity.encode()).hexdigest()[:24])
            if key in notices and notices[key] != event:
                raise RecordedShiftError("Конфликт повторяющихся уведомлений")
            notices[key] = event
            history_notice.append(at)
            observed(order_id, at)
        if not feeds and not notices:
            raise RecordedShiftError("Для выбранной смены нет событий")

        orders = {}
        for row in _projected_rows(folder / "orders.csv", _ORDER_FIELDS):
            # The full archive can contain millions of unrelated orders.
            order_id = row["order_id"].strip()
            if order_id not in referenced:
                continue
            order = {"order_id": _identifier(order_id, "order_id"),
                     "created_ts": _stamp(_csv_time(row["created_ts"], "created_ts")),
                     "from_zone": _identifier(row["from_zone"], "from_zone"),
                     "to_zone": _identifier(row["to_zone"], "to_zone")}
            for field in _ORDER_FIELDS[4:]:
                order[field] = _number(row[field], field, positive=field in {"trip_duration_s", "passenger_price", "recommended_price"})
            if order_id in orders and dict(orders[order_id]) != order:
                raise RecordedShiftError("Конфликт повторяющихся строк orders.csv")
            orders[order_id] = MappingProxyType(order)
        if referenced - orders.keys():
            raise RecordedShiftError("В orders.csv отсутствуют заказы, указанные в событиях смены")
        distances = {}
        for row in _projected_rows(folder / "zone_distances.csv", _DISTANCE_FIELDS):
            key = (_identifier(row["zone_a"], "zone_a"), _identifier(row["zone_b"], "zone_b"))
            value = _number(row["distance_km"], "distance_km")
            if key in distances and distances[key] != value:
                raise RecordedShiftError("Конфликт повторяющихся межрайонных расстояний")
            distances[key] = value
        recording = cls()
        recording._shift_id, recording._driver_id = selected, next(iter(drivers))
        recording._feeds = tuple(feeds[key] for key in sorted(feeds))
        recording._notices = tuple(notices[key] for key in sorted(notices))
        recording._feed_times = tuple(event.at for event in recording._feeds)
        recording._notice_times = tuple(event.at for event in recording._notices)
        # Training statistics count raw observation rows. Public replay still
        # coalesces duplicate timestamps/events, but its historical features
        # must preserve the same row multiplicity as the training pipeline.
        history_feed.sort(key=lambda item: item[0])
        recording._history_feed_times = tuple(at for at, _ in history_feed)
        prefix = [0]
        for _, count in history_feed:
            prefix.append(prefix[-1] + count)
        recording._history_feed_prefix = tuple(prefix)
        recording._history_notice_times = tuple(sorted(history_notice))
        recording._orders, recording._distances = MappingProxyType(orders), MappingProxyType(distances)
        recording._first_seen = MappingProxyType(first_seen)
        recording._seen = tuple(sorted((at, key) for key, at in first_seen.items()))
        recording._seen_times = tuple(at for at, _ in recording._seen)
        recording._start = min((*recording._feed_times[:1], *recording._notice_times[:1]))
        return recording

    @property
    def metadata(self):
        # No final time, future counts, reactions, outcomes or earnings.
        return {"shift_id": self._shift_id, "driver_id": self._driver_id,
                "source_start": _stamp(self._start), "start_at": _stamp(self._start),
                "timezone": "Asia/Yakutsk"}


class RecordedShiftRuntime:
    def __init__(self, recording, *, duration_seconds=None, notification_ttl_seconds=30,
                 clock=time.monotonic, wall_clock=_utc_now, run_id_factory=None):
        self._recording = recording
        self.notification_ttl_seconds = _number(notification_ttl_seconds, "notification_ttl_seconds", positive=True)
        # A normal replay covers the observed timeline, including the final
        # feed and the entire lifetime of the last notification. Order creation
        # times and outcomes must never determine its playback boundaries.
        self._natural_end = duration_seconds is None
        self._last_event_at = max((*recording._feed_times[-1:], *recording._notice_times[-1:]))
        if self._natural_end:
            ends = list(recording._feed_times[-1:])
            ends.extend(at + timedelta(seconds=self.notification_ttl_seconds)
                        for at in recording._notice_times[-1:])
            self._end_at = max(ends)
            self.duration_seconds = (self._end_at - recording._start).total_seconds()
        else:
            # Explicit caps are retained for internal probes/tests and keep
            # their historical half-open [start, end) event semantics.
            self.duration_seconds = _number(duration_seconds, "duration_seconds", positive=True)
            self._end_at = recording._start + timedelta(seconds=self.duration_seconds)
        self._clock, self._wall_clock = clock, wall_clock
        self._run_factory = run_id_factory or (lambda: uuid.uuid4().hex)
        self._lock = threading.RLock()
        self._run_id = self._started_clock = self._started_real = None
        self._last_elapsed = 0.0
        self._ledger, self._utterances = [], {}

    @property
    def run_id(self):
        with self._lock:
            return self._run_id

    @property
    def metadata(self):
        return {**self._recording.metadata, "duration_seconds": self.duration_seconds,
                "end_at": _stamp(self._end_at), "last_event_at": _stamp(self._last_event_at),
                "notification_ttl_seconds": self.notification_ttl_seconds, "speed": 1}

    def start(self, *, new_run=False):
        with self._lock:
            if self._run_id is None or new_run:
                tick = float(self._clock())
                if not math.isfinite(tick):
                    raise RecordedShiftError("Недопустимое значение монотонных часов")
                self._run_id = _identifier(self._run_factory(), "run_id")
                self._started_clock, self._started_real = tick, _real_time(self._wall_clock())
                self._last_elapsed = 0.0
                self._ledger, self._utterances = [], {}
            return self.snapshot()

    def _elapsed(self):
        if self._run_id is None:
            return 0.0
        tick = float(self._clock())
        if not math.isfinite(tick):
            raise RecordedShiftError("Недопустимое значение монотонных часов")
        self._last_elapsed = min(self.duration_seconds, max(self._last_elapsed, tick - self._started_clock, 0.0))
        return self._last_elapsed

    def snapshot(self):
        with self._lock:
            return self._snapshot(self._elapsed())

    def asof(self, csv_time):
        with self._lock:
            if self._run_id is None:
                raise RecordedShiftError("Воспроизведение ещё не запущено")
            at = _csv_time(csv_time)
            elapsed = (at - self._recording._start).total_seconds()
            # Compare at datetime's precision, as used to publish the snapshot.
            # Subtracting large monotonic floats may yield .001999999979 for
            # an exact 2 ms tick; it must not make our own .002 timestamp future.
            if at < self._recording._start or at > self._recording._start + timedelta(seconds=self._elapsed()):
                raise RecordedShiftError("Нельзя читать события будущего или до начала выбранной смены")
            return self._snapshot(elapsed)

    def history_context(self, at):
        """Observed event statistics in [at - 30 seconds, at), never future rows.

        Each feed row is an observation, including an empty feed. Its paired
        array length is the recorded count; this method exposes no order data
        or outcomes. Count every source row, matching the training features;
        public replay separately coalesces duplicate timestamps and events.
        """
        with self._lock:
            if self._run_id is None:
                raise RecordedShiftError("Воспроизведение ещё не запущено")
            at = _csv_time(at)
            if at < self._recording._start or at > self._recording._start + timedelta(seconds=self._elapsed()):
                raise RecordedShiftError("Нельзя читать события будущего или до начала выбранной смены")
            source = self._recording
            lower = at - timedelta(seconds=30)
            first = bisect_left(source._history_feed_times, lower)
            last = bisect_left(source._history_feed_times, at)
            count = last - first
            orders = source._history_feed_prefix[last] - source._history_feed_prefix[first]
            notices = bisect_left(source._history_notice_times, at) - bisect_left(source._history_notice_times, lower)
            return {"feed_count_30s": count,
                    "feed_orders_mean_30s": orders / count if count else 0.0,
                    "notification_count_30s": notices}

    def csv_time_at(self, real_ts):
        """Map an actual, acknowledged speech instant to this run's CSV clock."""
        with self._lock:
            if self._run_id is None:
                raise RecordedShiftError("Воспроизведение ещё не запущено")
            real = _real_time(real_ts)
            seconds = (real - self._started_real).total_seconds()
            if real < self._started_real or real > self._started_real + timedelta(seconds=self._elapsed()):
                raise RecordedShiftError("Метка речи вне уже прошедшего времени запуска")
            return _stamp(self._recording._start + timedelta(seconds=min(seconds, self.duration_seconds)))

    def distance(self, zone_a, zone_b):
        return self._recording._distances.get((_identifier(zone_a, "zone_a"), _identifier(zone_b, "zone_b")))

    def nearby_zones(self, origin):
        return nearby_zones(origin, self._recording._distances)

    def _snapshot(self, elapsed):
        source = self._recording
        idle = self._run_id is None
        finished = not idle and elapsed >= self.duration_seconds
        at = source._start + timedelta(seconds=elapsed)
        # The final recorded feed belongs to a complete replay, even when it
        # is the only event. Only an explicit test/probe cap excludes its end.
        cutoff = at - timedelta(microseconds=1) if finished and not self._natural_end else at
        result = {**self.metadata, "run_id": self._run_id, "snapshot_id": None,
                  "status": "idle" if idle else "finished" if finished else "running",
                  "simulated_at": None if idle else _stamp(at),
                  "started_real_at": _utc_stamp(self._started_real) if self._started_real else None,
                  "elapsed_seconds": round(elapsed, 3), "remaining_seconds": round(max(0, self.duration_seconds-elapsed), 3),
                  "driver_zone": None, "feed": {"ts": None, "radius_m": None, "orders": []},
                  "notifications": [], "known_orders": []}
        if idle:
            return result
        known = {}
        for _, order_id in source._seen[:bisect_right(source._seen_times, cutoff)]:
            row = source._orders[order_id]
            if _csv_time(row["created_ts"]) <= cutoff:
                known[order_id] = {**row, "observed_first_ts": _stamp(source._first_seen[order_id])}
        result["known_orders"] = list(known.values())
        feed_index = bisect_right(source._feed_times, cutoff) - 1
        last_feed = source._feeds[feed_index] if feed_index >= 0 else None
        notice_end = bisect_right(source._notice_times, cutoff)
        last_notice = source._notices[notice_end-1] if notice_end else None
        if last_feed is not None:
            result["feed"] = {"ts": _stamp(last_feed.at), "radius_m": last_feed.radius,
                              "orders": [{**known[key], "pickup_m": pickup} for key, pickup in last_feed.pairs if key in known]}
            result["driver_zone"] = last_feed.zone
        if last_notice is not None and (last_feed is None or last_notice.at > last_feed.at):
            result["driver_zone"] = last_notice.zone
        identity = json.dumps([self._run_id, result["feed"]["ts"],
                               [row["order_id"] for row in result["feed"]["orders"]]], separators=(",", ":"))
        result["snapshot_id"] = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
        if not finished:
            first_active = bisect_right(source._notice_times, at - timedelta(seconds=self.notification_ttl_seconds))
            for event in source._notices[first_active:notice_end]:
                if event.order_id not in known:
                    continue
                expires = min(self._end_at, event.at + timedelta(seconds=self.notification_ttl_seconds))
                result["notifications"].append({"id": event.event_id, "run_id": self._run_id,
                    "order_id": event.order_id, "sent_ts": _stamp(event.at), "expires_at": _stamp(expires),
                    "remaining_seconds": round(max(0, (expires-at).total_seconds()), 3),
                    "driver_zone": event.zone, "price": event.price, "pickup_m": event.pickup, "wave": event.wave,
                    "order": {**known[event.order_id], "pickup_m": event.pickup}})
        return result

    def validate_visible(self, order_id, *, run_id=None, notification_id=None):
        order_id = _identifier(order_id, "order_id")
        with self._lock:
            current = self.snapshot()
            if current["status"] != "running" or run_id is not None and run_id != self._run_id:
                raise RecordedShiftError("Запуск завершён, не начат или изменился")
            if notification_id is not None:
                for event in current["notifications"]:
                    if event["id"] == notification_id and event["order_id"] == order_id:
                        return dict(event["order"])
                raise RecordedShiftError("Уведомление истекло или больше не доступно")
            for order in current["feed"]["orders"]:
                if order["order_id"] == order_id:
                    return dict(order)
            for event in current["notifications"]:
                if event["order_id"] == order_id:
                    return dict(event["order"])
            raise RecordedShiftError("Заказ сейчас не виден в ленте или уведомлении")

    def record_action(self, action, order_id=None, bid=None, *, utterance_id, run_id=None):
        """An intervention is an audit fact, never a rewrite of the recording."""
        action, utterance_id = _identifier(action, "action"), _identifier(utterance_id, "utterance_id")
        order_id = _identifier(order_id, "order_id") if order_id is not None else None
        if bid is not None:
            bid = _number(bid, "bid", positive=True)
            if bid > 100000 or abs(bid * 100-round(bid * 100)) > 1e-7:
                raise RecordedShiftError("Недопустимая ставка")
        if action == "bid" and bid is None:
            raise RecordedShiftError("Для ставки требуется сумма")
        if action in {"accept", "bid", "skip", "decline", "complete"} and order_id is None:
            raise RecordedShiftError("Для действия требуется конкретный order_id")
        identity = (action, order_id, bid)
        with self._lock:
            if run_id is not None and run_id != self._run_id:
                raise RecordedShiftError("Запуск изменился")
            previous = self._utterances.get(utterance_id)
            if previous is not None:
                if previous[0] != identity:
                    raise RecordedShiftError("utterance_id уже использован для другого действия")
                return dict(previous[1])
            current = self.snapshot()
            if current["status"] != "running":
                raise RecordedShiftError("Воспроизведение не выполняется")
            if order_id is not None:
                if action == "complete":
                    last = next((entry for entry in reversed(self._ledger)
                                 if entry["order_id"] == order_id and entry["action"] in {"accept", "bid", "complete"}), None)
                    if last is None or last["action"] not in {"accept", "bid"}:
                        raise RecordedShiftError("Нет принятого незавершённого заказа с этим order_id")
                else:
                    self.validate_visible(order_id, run_id=self._run_id)
            entry = {"run_id": self._run_id, "ts": current["simulated_at"], "real_ts": _utc_stamp(self._wall_clock()),
                     "utterance_id": utterance_id, "action": action, "order_id": order_id, "bid": bid,
                     "counterfactual": True}
            self._ledger.append(entry)
            self._utterances[utterance_id] = (identity, entry)
            return dict(entry)

    def actions(self):
        with self._lock:
            return [dict(row) for row in self._ledger]


class RecordedSpeechLog:
    """Seven-column CSV of actual speech acknowledgements, with persistent IDs.

Call append only for actual speech, never for queued TTS or internal reasoning.
One utterance may refer to several orders: its rows form a single durable,
idempotent batch. The sidecar also reads legacy single-row journal entries;
the public CSV keeps exactly the requested seven columns.
"""

    COLUMNS = ("ts", "speaker", "order_id", "action", "bid", "text", "real_ts")

    def __init__(self, path, *, csv_now: Callable, real_now: Callable = _utc_now,
                 timezone_name="Asia/Yakutsk"):
        try:
            self._timezone = ZoneInfo(timezone_name)
        except (ValueError, TypeError, ZoneInfoNotFoundError) as exc:
            raise RecordedShiftError("Неизвестный часовой пояс журнала") from exc
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._journal = self.path.with_name(self.path.name + ".utterances.jsonl")
        self._csv_now, self._real_now = csv_now, real_now
        self._lock, self._records = threading.RLock(), {}
        self._csv_pending = False
        if self._journal.exists():
            with self._journal.open(encoding="utf-8") as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                        key = _identifier(event["utterance_id"], "utterance_id")
                        if "rows" in event and "row" in event:
                            raise ValueError("Invalid journal record")
                        rows = event["rows"] if "rows" in event else [event["row"]]
                        if (not isinstance(rows, list) or not rows or key in self._records
                                or any(not isinstance(row, dict) or set(row) != set(self.COLUMNS)
                                       for row in rows)):
                            raise ValueError("Invalid journal record")
                        identities = [row["order_id"] for row in rows]
                        shared = {field: rows[0][field] for field in self.COLUMNS if field != "order_id"}
                        if (any(not isinstance(identity, str) for identity in identities)
                                or len(set(identities)) != len(identities)
                                or (len(rows) > 1 and "" in identities)
                                or any(any(row[field] != value for field, value in shared.items())
                                       for row in rows)):
                            raise ValueError("Invalid utterance batch")
                        self._records[key] = rows
                    except (ValueError, KeyError, TypeError) as exc:
                        raise RecordedShiftError("Повреждён журнал речевых событий") from exc
        elif self.path.exists() and self.path.stat().st_size:
            with self.path.open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.reader(stream))
            if rows != [list(self.COLUMNS)]:
                raise RecordedShiftError("Существующий речевой CSV не имеет журнала идемпотентности")
        # Recover an acknowledged event if the process stopped after its journal
        # commit and before the CSV flush. Recover every row of the utterance.
        self._write_csv()

    def _write_csv(self):
        temporary = self.path.with_name(self.path.name + ".writing")
        with temporary.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=self.COLUMNS)
            writer.writeheader()
            for rows in self._records.values():
                writer.writerows(rows)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)
        self._csv_pending = False

    def append(self, *, csv_ts, speaker, order_id=None, order_ids=None, action, bid=None, text, real_ts, utterance_id):
        key = _identifier(utterance_id, "utterance_id")
        if speaker not in {"assistant", "driver"}:
            raise RecordedShiftError("speaker должен быть assistant или driver")
        if not isinstance(text, str) or not text.strip() or len(text) > 10000:
            raise RecordedShiftError("Нужен непустой текст фактически произнесённой реплики")
        csv_at, real_at = _csv_time(csv_ts), _real_time(real_ts)
        action = _identifier(action, "action")
        allowed = {"announce", "recommend", "info"} if speaker == "assistant" else {"command"}
        if action not in allowed:
            raise RecordedShiftError("action не соответствует роли speaker")
        if order_ids is None:
            identities = [_identifier(order_id, "order_id")] if order_id is not None else [""]
        else:
            if order_id is not None or isinstance(order_ids, (str, bytes, dict)):
                raise RecordedShiftError("Укажите order_id либо список order_ids")
            try:
                identities = list(dict.fromkeys(_identifier(item, "order_id") for item in order_ids))
            except TypeError as exc:
                raise RecordedShiftError("order_ids должен быть последовательностью идентификаторов") from exc
            if not identities:
                identities = [""]
        if bid is not None:
            bid = _number(bid, "bid", positive=True)
            if bid > 100000 or abs(bid * 100-round(bid * 100)) > 1e-7:
                raise RecordedShiftError("Недопустимая ставка")
        row = dict(zip(self.COLUMNS, (csv_at.isoformat(sep=" ", timespec="seconds"), speaker, "", action,
                   format(bid, ".2f").rstrip("0").rstrip(".") if bid is not None else "", text,
                   real_at.astimezone(self._timezone).replace(tzinfo=None).isoformat(sep=" ", timespec="milliseconds"))))
        rows = [dict(row, order_id=identity) for identity in identities]
        with self._lock:
            if self._csv_pending:
                # A committed journal batch may outlive a failed CSV replace.
                # Repair before either acknowledging a retry or appending more.
                self._write_csv()
            if key in self._records:
                # The same set of references is the same utterance, even if an
                # unordered caller supplies the IDs in a different order on retry.
                if ({item["order_id"]: item for item in self._records[key]}
                        != {item["order_id"]: item for item in rows}):
                    raise RecordedShiftError("utterance_id уже использован для другой реплики")
                return False
            now = self._csv_now()
            if now is None or csv_at > _csv_time(now) or real_at > _real_time(self._real_now()):
                raise RecordedShiftError("Нельзя записать ещё не наступившее речевое событие")
            event = json.dumps({"utterance_id": key, "rows": rows}, ensure_ascii=False)
            with self._journal.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(event + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            self._records[key] = rows
            self._csv_pending = True
            if len(rows) > 1:
                # Publish a multi-order utterance in one replace: readers see
                # either the old CSV or the complete batch, never half a phrase.
                self._write_csv()
                return True
            try:
                with self.path.open("a", encoding="utf-8", newline="") as stream:
                    csv.DictWriter(stream, fieldnames=self.COLUMNS).writerows(rows)
                    stream.flush()
                    os.fsync(stream.fileno())
                self._csv_pending = False
            except OSError:
                self._write_csv()
            return True
