from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3

import pandas as pd

from ..data import DataError, identifier, timestamp
from .schemas import DriverProfile, DriverState, OrderInput, OrderStatus, BidInput

SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders(
 order_id TEXT PRIMARY KEY, created_ts TEXT NOT NULL, from_zone TEXT NOT NULL, to_zone TEXT NOT NULL,
 trip_distance_m REAL NOT NULL, trip_duration_s REAL NOT NULL, passenger_price REAL NOT NULL,
 recommended_price REAL NOT NULL, passenger_id TEXT, status TEXT NOT NULL DEFAULT 'open',
 final_price REAL, expires_ts TEXT, updated_ts TEXT, historical INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS orders_time_zone ON orders(created_ts,from_zone);
CREATE INDEX IF NOT EXISTS orders_open ON orders(status,historical,expires_ts);
CREATE INDEX IF NOT EXISTS orders_passenger ON orders(passenger_id,created_ts);
CREATE TABLE IF NOT EXISTS order_assignments(order_id TEXT PRIMARY KEY, driver_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bids(
 order_id TEXT NOT NULL, driver_id TEXT NOT NULL, bid_ts TEXT NOT NULL, bid_price REAL NOT NULL,
 pickup_m REAL, pickup_s REAL, source TEXT NOT NULL, outcome TEXT NOT NULL,
 accept_ts TEXT, done_ts TEXT, resolved_ts TEXT, shift_id TEXT,
 PRIMARY KEY(order_id,driver_id,bid_ts));
CREATE INDEX IF NOT EXISTS bids_driver_time ON bids(driver_id,bid_ts);
CREATE INDEX IF NOT EXISTS bids_resolved ON bids(resolved_ts);
CREATE TABLE IF NOT EXISTS shifts(
 shift_id TEXT PRIMARY KEY, driver_id TEXT NOT NULL, shift_start TEXT NOT NULL, shift_end TEXT NOT NULL,
 rides INTEGER NOT NULL, earnings REAL NOT NULL);
CREATE INDEX IF NOT EXISTS shifts_driver ON shifts(driver_id,shift_start);
CREATE TABLE IF NOT EXISTS trips(
 order_id TEXT PRIMARY KEY, driver_id TEXT NOT NULL, started_ts TEXT NOT NULL, done_ts TEXT NOT NULL,
 fare REAL NOT NULL, distance_km REAL NOT NULL, pickup_km REAL,
 net_at_completion REAL, historical INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS trips_driver ON trips(driver_id,done_ts);
CREATE TABLE IF NOT EXISTS zone_slots(
 slot_start TEXT NOT NULL, zone TEXT NOT NULL, orders INTEGER NOT NULL,
 rides INTEGER, avg_passenger_price REAL, drivers_with_bids INTEGER,
 PRIMARY KEY(slot_start,zone));
CREATE TABLE IF NOT EXISTS distances(zone_a TEXT NOT NULL, zone_b TEXT NOT NULL, km REAL NOT NULL,
 PRIMARY KEY(zone_a,zone_b));
CREATE TABLE IF NOT EXISTS coverage(start_ts TEXT NOT NULL, end_ts TEXT NOT NULL, source TEXT NOT NULL,
 PRIMARY KEY(start_ts,end_ts,source));
CREATE TABLE IF NOT EXISTS drivers(driver_id TEXT PRIMARY KEY, profile TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS credentials(token_hash TEXT PRIMARY KEY, driver_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS driver_states(
 event_id TEXT PRIMARY KEY, driver_id TEXT NOT NULL, at TEXT NOT NULL, zone TEXT NOT NULL,
 status TEXT NOT NULL, order_id TEXT, UNIQUE(driver_id,at));
CREATE INDEX IF NOT EXISTS states_driver ON driver_states(driver_id,at);
CREATE TABLE IF NOT EXISTS event_receipts(event_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS event_log(event_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(order_id TEXT PRIMARY KEY, created_ts TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, error TEXT);
CREATE TABLE IF NOT EXISTS notifications(
 id INTEGER PRIMARY KEY AUTOINCREMENT, driver_id TEXT NOT NULL, order_id TEXT NOT NULL,
 created_ts TEXT NOT NULL, expires_ts TEXT NOT NULL, payload TEXT NOT NULL, acknowledged_ts TEXT,
 UNIQUE(driver_id,order_id));
CREATE INDEX IF NOT EXISTS notifications_driver ON notifications(driver_id,id);
CREATE TABLE IF NOT EXISTS recommendations(
 id TEXT PRIMARY KEY, driver_id TEXT NOT NULL, created_ts TEXT NOT NULL, end_ts TEXT NOT NULL,
 kind TEXT NOT NULL, payload TEXT NOT NULL, modeled_net REAL, baseline_net REAL,
 decision TEXT, decision_ts TEXT);
CREATE INDEX IF NOT EXISTS recommendations_driver ON recommendations(driver_id,created_ts);
"""


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(SCHEMA)
            db.execute("INSERT OR IGNORE INTO metadata VALUES('schema_version','1')")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def rows(self, sql, parameters=()):
        with self.connect() as db:
            return [dict(row) for row in db.execute(sql, parameters)]

    def metadata(self, key, default=None):
        values = self.rows("SELECT value FROM metadata WHERE key=?", (key,))
        return json.loads(values[0]["value"]) if values else default

    def set_metadata(self, key, value):
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO metadata VALUES(?,?)", (key, dumps(value))
            )

    def create_driver(self, driver_id, profile=None):
        driver = identifier(driver_id)
        value = (profile or DriverProfile()).model_dump()
        token = secrets.token_urlsafe(32)
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO drivers VALUES(?,?)", (driver, dumps(value))
            )
            db.execute(
                "INSERT INTO credentials VALUES(?,?)",
                (hashlib.sha256(token.encode()).hexdigest(), driver),
            )
        return token

    def authenticate(self, token):
        result = self.rows(
            "SELECT driver_id FROM credentials WHERE token_hash=?",
            (hashlib.sha256(token.encode()).hexdigest(),),
        )
        return result[0]["driver_id"] if result else None

    def profile(self, driver):
        rows = self.rows("SELECT profile FROM drivers WHERE driver_id=?", (driver,))
        if not rows:
            raise DataError("Водитель не зарегистрирован")
        return DriverProfile(**json.loads(rows[0]["profile"]))

    def update_profile(self, driver, profile):
        with self.connect() as db:
            db.execute(
                "UPDATE drivers SET profile=? WHERE driver_id=?",
                (dumps(profile.model_dump()), driver),
            )

    @staticmethod
    def _receipt(db, event_id, payload):
        # Serialize the receipt check and write, including concurrent retries.
        db.execute("BEGIN IMMEDIATE")
        fingerprint = hashlib.sha256(dumps(payload).encode()).hexdigest()
        existing = db.execute(
            "SELECT fingerprint FROM event_receipts WHERE event_id=?", (event_id,)
        ).fetchone()
        if existing:
            if existing[0] != fingerprint:
                raise DataError("event_id уже использован с другим содержимым")
            return False
        db.execute("INSERT INTO event_receipts VALUES(?,?)", (event_id, fingerprint))
        db.execute("INSERT INTO event_log VALUES(?,?)", (event_id, dumps(payload)))
        return True

    @staticmethod
    def _market_changed(db):
        db.execute(
            "INSERT INTO metadata VALUES('market_revision','1') ON CONFLICT(key) DO UPDATE SET value=CAST(CAST(value AS INTEGER)+1 AS TEXT)"
        )

    def add_state(self, driver: str, state: DriverState):
        payload = {**state.model_dump(), "driver_id": driver}
        with self.connect() as db:
            if not self._receipt(db, "state:" + state.event_id, payload):
                return False
            db.execute(
                "INSERT INTO driver_states VALUES(?,?,?,?,?,?)",
                (
                    state.event_id,
                    driver,
                    state.at,
                    state.zone,
                    state.status,
                    state.order_id,
                ),
            )
            if state.status == "available":
                db.execute(
                    "UPDATE jobs SET state='pending' WHERE state='done' AND order_id IN (SELECT order_id FROM orders WHERE status='open' AND created_ts<=? AND expires_ts>?)",
                    (state.at, state.at),
                )
        return True

    def state(self, driver, at):
        rows = self.rows(
            "SELECT * FROM driver_states WHERE driver_id=? AND at<=? ORDER BY at DESC LIMIT 1",
            (driver, str(timestamp(at))),
        )
        return rows[0] if rows else None

    def add_order(self, order: OrderInput):
        row = order.model_dump()
        with self.connect() as db:
            if not self._receipt(db, "order:" + order.order_id, row):
                return False
            db.execute(
                """INSERT INTO orders(order_id,created_ts,from_zone,to_zone,trip_distance_m,trip_duration_s,
                       passenger_price,recommended_price,passenger_id,expires_ts,updated_ts)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                tuple(
                    row[k]
                    for k in (
                        "order_id",
                        "created_ts",
                        "from_zone",
                        "to_zone",
                        "trip_distance_m",
                        "trip_duration_s",
                        "passenger_price",
                        "recommended_price",
                        "passenger_id",
                        "expires_ts",
                    )
                )
                + (order.created_ts,),
            )
            db.execute(
                "INSERT INTO jobs(order_id,created_ts) VALUES(?,?)",
                (order.order_id, order.created_ts),
            )
            slot = timestamp(order.created_ts).floor("15min")
            corrected = db.execute(
                """UPDATE zone_slots SET orders=orders+1 WHERE slot_start=? AND zone=?
                          AND EXISTS (SELECT 1 FROM coverage WHERE start_ts<=? AND end_ts>=?)""",
                (
                    str(slot),
                    order.from_zone,
                    str(slot),
                    str(slot + pd.Timedelta(minutes=15)),
                ),
            ).rowcount
            if corrected:
                self._market_changed(db)
        return True

    def update_order(self, order_id, event: OrderStatus):
        with self.connect() as db:
            if not self._receipt(
                db,
                "order_status:" + event.event_id,
                {**event.model_dump(), "order_id": order_id},
            ):
                return False
            row = db.execute(
                "SELECT * FROM orders WHERE order_id=?", (order_id,)
            ).fetchone()
            if not row:
                raise DataError("Заказ не найден")
            if event.at < row["created_ts"] or (
                row["updated_ts"] and event.at < row["updated_ts"]
            ):
                raise DataError("Обновление заказа старше его текущего состояния")
            allowed = {
                "open": {"accepted", "cancelled", "completed"},
                "accepted": {"cancelled", "completed"},
                "completed": set(),
                "cancelled": set(),
            }
            if event.status not in allowed.get(row["status"], set()):
                raise DataError("Недопустимый переход состояния заказа")
            assigned = db.execute(
                "SELECT driver_id FROM order_assignments WHERE order_id=?", (order_id,)
            ).fetchone()
            if assigned and event.driver_id and assigned[0] != event.driver_id:
                raise DataError("Заказ назначен другому водителю")
            if event.status in ("accepted", "completed"):
                db.execute(
                    "INSERT OR IGNORE INTO order_assignments VALUES(?,?)",
                    (order_id, event.driver_id),
                )
            if event.status == "completed":
                if event.driver_id is None or event.final_price is None:
                    raise DataError("Для завершения нужны driver_id и final_price")
                profile_row = db.execute(
                    "SELECT profile FROM drivers WHERE driver_id=?", (event.driver_id,)
                ).fetchone()
                profile = (
                    DriverProfile(**json.loads(profile_row[0])) if profile_row else None
                )
                pickup = db.execute(
                    "SELECT pickup_m,accept_ts FROM bids WHERE order_id=? AND driver_id=? ORDER BY bid_ts DESC LIMIT 1",
                    (order_id, event.driver_id),
                ).fetchone()
                pickup_km = (
                    pickup[0] / 1000
                    if pickup and pickup[0] is not None
                    else event.pickup_km
                )
                started = pickup[1] if pickup and pickup[1] else row["created_ts"]
                net = (
                    (
                        event.final_price * (1 - profile.commission_fraction)
                        - (row["trip_distance_m"] / 1000 + pickup_km)
                        * profile.cost_per_km
                    )
                    if profile and pickup_km is not None
                    else None
                )
                db.execute(
                    "INSERT INTO trips VALUES(?,?,?,?,?,?,?,?,0)",
                    (
                        order_id,
                        event.driver_id,
                        started,
                        event.at,
                        event.final_price,
                        row["trip_distance_m"] / 1000,
                        pickup_km,
                        net,
                    ),
                )
            db.execute(
                "UPDATE orders SET status=?,final_price=?,updated_ts=? WHERE order_id=?",
                (event.status, event.final_price, event.at, order_id),
            )
        return True

    def add_bid(self, bid: BidInput):
        with self.connect() as db:
            if not self._receipt(db, "bid:" + bid.event_id, bid.model_dump()):
                return False
            order = db.execute(
                "SELECT created_ts FROM orders WHERE order_id=?", (bid.order_id,)
            ).fetchone()
            if not order or bid.bid_ts < order[0]:
                raise DataError("Заказ не найден или ставка сделана до создания заказа")
            old = db.execute(
                "SELECT resolved_ts,bid_price,pickup_m,pickup_s,source FROM bids WHERE order_id=? AND driver_id=? AND bid_ts=?",
                (bid.order_id, bid.driver_id, bid.bid_ts),
            ).fetchone()
            if old and old[0] and (bid.resolved_ts is None or bid.resolved_ts < old[0]):
                raise DataError(
                    "Нельзя заменить результат ставки более ранним состоянием"
                )
            if old and tuple(old[1:]) != (
                bid.bid_price,
                bid.pickup_m,
                bid.pickup_s,
                bid.source,
            ):
                raise DataError(
                    "Нельзя изменить исходную цену или подачу уже записанной ставки"
                )
            db.execute(
                """INSERT INTO bids VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)
                       ON CONFLICT(order_id,driver_id,bid_ts) DO UPDATE SET outcome=excluded.outcome,
                       accept_ts=excluded.accept_ts,done_ts=excluded.done_ts,resolved_ts=excluded.resolved_ts""",
                (
                    bid.order_id,
                    bid.driver_id,
                    bid.bid_ts,
                    bid.bid_price,
                    bid.pickup_m,
                    bid.pickup_s,
                    bid.source,
                    bid.outcome,
                    bid.accept_ts,
                    bid.done_ts,
                    bid.resolved_ts,
                ),
            )
        return True

    def add_coverage(self, start, end):
        start, end = timestamp(start), timestamp(end)
        if start >= end or start != start.floor("15min") or end != end.floor("15min"):
            raise DataError(
                "Покрытие — непустой диапазон полных 15-минутных интервалов"
            )
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT OR IGNORE INTO coverage VALUES(?,?,'live')",
                (str(start), str(end)),
            )
            zones_row = db.execute(
                "SELECT value FROM metadata WHERE key='zones'"
            ).fetchone()
            if zones_row:
                zones = json.loads(zones_row[0])
                totals = db.execute(
                    """SELECT substr(created_ts,1,14)||printf('%02d',CAST(substr(created_ts,15,2) AS INTEGER)/15*15)||':00' AS slot,
                                     from_zone,COUNT(*) FROM orders WHERE created_ts>=? AND created_ts<? GROUP BY slot,from_zone""",
                    (str(start), str(end)),
                ).fetchall()
                counts = {(r[0], r[1]): r[2] for r in totals}
                db.executemany(
                    """INSERT INTO zone_slots(slot_start,zone,orders) VALUES(?,?,?)
                                  ON CONFLICT(slot_start,zone) DO UPDATE SET orders=excluded.orders""",
                    (
                        (str(slot), zone, counts.get((str(slot), zone), 0))
                        for slot in pd.date_range(
                            start, end - pd.Timedelta(minutes=15), freq="15min"
                        )
                        for zone in zones
                    ),
                )
            self._market_changed(db)

    def log_recommendation(
        self, driver, at, end, kind, payload, modeled_net=None, baseline_net=None
    ):
        key = secrets.token_hex(16)
        with self.connect() as db:
            db.execute(
                "INSERT INTO recommendations VALUES(?,?,?,?,?,?,?,?,NULL,NULL)",
                (
                    key,
                    driver,
                    str(timestamp(at)),
                    str(timestamp(end)),
                    kind,
                    dumps(payload),
                    modeled_net,
                    baseline_net,
                ),
            )
        return key

    def feedback(self, driver, key, decision, at):
        if decision not in ("accepted", "ignored"):
            raise DataError("decision: accepted или ignored")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT created_ts,decision FROM recommendations WHERE id=? AND driver_id=?",
                (key, driver),
            ).fetchone()
            if not row:
                raise DataError("Рекомендация не найдена")
            if timestamp(at) < timestamp(row[0]):
                raise DataError("Ответ раньше рекомендации")
            if row[1] is not None and row[1] != decision:
                raise DataError("Решение уже записано")
            db.execute(
                "UPDATE recommendations SET decision=?,decision_ts=? WHERE id=? AND driver_id=?",
                (decision, str(timestamp(at)), key, driver),
            )

    def activity(self, driver, at):
        at = timestamp(at)
        start = at - pd.Timedelta(hours=24)
        rows = self.rows(
            "SELECT * FROM driver_states WHERE driver_id=? AND at>=? AND at<=? ORDER BY at",
            (driver, str(start), str(at)),
        )
        # Consecutive heartbeats must not split a single rest interval into short rests.
        merged = []
        for row in rows:
            if merged and row["status"] == merged[-1]["status"]:
                continue
            merged.append(row)
        rows = merged
        continuous, active, session_start, last_status = 0.0, 0.0, None, "offline"
        profile = self.profile(driver)
        for i, row in enumerate(rows):
            moment = timestamp(row["at"])
            end = timestamp(rows[i + 1]["at"]) if i + 1 < len(rows) else at
            minutes = max(0.0, (end - moment).total_seconds() / 60)
            if row["status"] in ("available", "on_trip"):
                if session_start is None:
                    session_start = moment
                active += minutes
                continuous += minutes
            elif minutes >= profile.break_minutes:
                continuous = 0.0
                if row["status"] == "offline":
                    active, session_start = 0.0, None
            last_status = row["status"]
        return dict(
            active_minutes=round(active, 2),
            continuous_active_minutes=round(continuous, 2),
            session_start=str(session_start) if session_start is not None else None,
            status=last_status,
        )
