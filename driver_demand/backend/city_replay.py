"""A timestamp-faithful archive player with isolated, persistent interventions.

The source database is always attached with ``mode=ro``.  The small derived
indexes are built once in the marked demo database, not on each seek.  An order
whose closing time is absent cannot be offered as if its lifetime were known.
In particular, neither trip_duration_s nor a made-up expiry reconstructs it.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import math
from pathlib import Path
import sqlite3
from threading import RLock
import uuid

import pandas as pd

from ..data import DataError, identifier, timestamp


SCHEMA = """
CREATE TABLE IF NOT EXISTS demo_replay_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS demo_replay_accepts(
 order_id TEXT PRIMARY KEY,driver_id TEXT NOT NULL,bid_ts TEXT NOT NULL,
 accept_ts TEXT NOT NULL,done_ts TEXT,bid_price REAL,pickup_m REAL,pickup_s REAL);
CREATE INDEX IF NOT EXISTS demo_replay_accept_time ON demo_replay_accepts(accept_ts);
CREATE INDEX IF NOT EXISTS demo_replay_done_time ON demo_replay_accepts(done_ts);
CREATE INDEX IF NOT EXISTS demo_replay_driver_accept ON demo_replay_accepts(driver_id,accept_ts);
CREATE TABLE IF NOT EXISTS demo_replay_lifecycles(
 order_id TEXT PRIMARY KEY,created_ts TEXT NOT NULL,from_zone TEXT NOT NULL,
 close_ts TEXT NOT NULL,close_status TEXT NOT NULL,accept_ts TEXT,driver_id TEXT);
CREATE INDEX IF NOT EXISTS demo_replay_live ON demo_replay_lifecycles(close_ts,created_ts);
CREATE INDEX IF NOT EXISTS demo_replay_created ON demo_replay_lifecycles(created_ts DESC,close_ts);
CREATE INDEX IF NOT EXISTS demo_replay_zone_live ON demo_replay_lifecycles(from_zone,close_ts,created_ts);
CREATE TABLE IF NOT EXISTS demo_replay_bid_events(
 order_id TEXT NOT NULL,driver_id TEXT NOT NULL,bid_ts TEXT NOT NULL,bid_price REAL,
 PRIMARY KEY(order_id,driver_id,bid_ts));
CREATE INDEX IF NOT EXISTS demo_replay_bid_time ON demo_replay_bid_events(bid_ts);
CREATE INDEX IF NOT EXISTS demo_replay_driver_bid ON demo_replay_bid_events(driver_id,bid_ts);
CREATE TABLE IF NOT EXISTS demo_replay_runs(
 run_id TEXT PRIMARY KEY,at TEXT NOT NULL,created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS demo_replay_run_periods(
 run_id TEXT PRIMARY KEY,start_at TEXT NOT NULL,start_known INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS demo_replay_control(id INTEGER PRIMARY KEY CHECK(id=1),run_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS demo_replay_claims(
 run_id TEXT NOT NULL,order_id TEXT NOT NULL,driver_id TEXT NOT NULL,
 claimed_ts TEXT NOT NULL,price REAL NOT NULL,pickup_km REAL,pickup_seconds REAL,
 done_ts TEXT,PRIMARY KEY(run_id,order_id));
CREATE INDEX IF NOT EXISTS demo_replay_driver_claim ON demo_replay_claims(run_id,driver_id,claimed_ts);
CREATE TABLE IF NOT EXISTS demo_replay_queue(
 run_id TEXT NOT NULL,order_id TEXT NOT NULL,driver_id TEXT NOT NULL,
 after_order_id TEXT NOT NULL,started_ts TEXT,PRIMARY KEY(run_id,order_id));
CREATE UNIQUE INDEX IF NOT EXISTS demo_replay_one_queued
 ON demo_replay_queue(run_id,driver_id) WHERE started_ts IS NULL;
"""


class CityReplay:
    """Archive clock and claims. All methods return JSON-compatible values.

    ``seek`` always starts a new run, keeping old claims for audit. ``advance``
    only moves forward in the current run. The caller controls wall-clock pace.
    ``orders`` defaults to currently open, fully timed orders; ``order`` also
    exposes accepted/completed/unknown states for inspection. No method writes
    the source or the original demo's orders/trips/driver_states tables.
    """

    def __init__(self, store_or_path, source_path=None):
        self.path = Path(getattr(store_or_path, "path", store_or_path)).resolve()
        self.lock = RLock()
        if not self.path.is_file():
            raise DataError(
                "Для воспроизведения нужна существующая демонстрационная база"
            )
        with sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True) as db:
            metadata = dict(db.execute("SELECT key,value FROM metadata"))
        if json.loads(metadata.get("demo_simulator", "false")) is not True:
            raise DataError(
                "Воспроизведение разрешено только в помеченной демонстрационной базе"
            )
        source = source_path or json.loads(metadata.get("demo_source", "null"))
        if not source:
            raise DataError("Не указан исходный архив demo_source")
        self.source_path = Path(source).resolve()
        if self.source_path == self.path or not self.source_path.is_file():
            raise DataError(
                "Исходный архив должен существовать отдельно от демонстрационной базы"
            )
        stat = self.source_path.stat()
        fingerprint = json.dumps(
            [str(self.source_path), stat.st_size, stat.st_mtime_ns]
        )
        with self.connect() as db:
            db.executescript(SCHEMA)
            saved = db.execute(
                "SELECT value FROM demo_replay_meta WHERE key='source_fingerprint'"
            ).fetchone()
            if saved and saved[0] != fingerprint:
                raise DataError(
                    "Исходный архив изменился; для нового архива нужна отдельная демобаза"
                )
            if not saved:
                self._index_source(db, fingerprint)
            self._migrate_simulation_filter(db)
            self._bounds = json.loads(
                db.execute(
                    "SELECT value FROM demo_replay_meta WHERE key='bounds'"
                ).fetchone()[0]
            )
            coverage = db.execute(
                "SELECT MIN(start_ts),MAX(end_ts) FROM archive.coverage"
            ).fetchone()
            if coverage[0] and coverage[1]:
                # Coverage describes the observed interval, including quiet
                # seconds before the first/after the last recorded order.
                self._bounds["start"] = str(
                    min(timestamp(self._bounds["start"]), timestamp(coverage[0]))
                )
                self._bounds["end"] = str(
                    max(
                        timestamp(self._bounds["end"]),
                        timestamp(coverage[1]) - pd.Timedelta(microseconds=1),
                    )
                )
                db.execute(
                    "UPDATE demo_replay_meta SET value=? WHERE key='bounds'",
                    (json.dumps(self._bounds, ensure_ascii=False),),
                )
            if not db.execute("SELECT 1 FROM demo_replay_control").fetchone():
                self._new_run(db, self._bounds["start"])
            # Earlier versions did not save the initial archive-clock instant.
            # Preserve their current run and make the chart baseline explicit,
            # rather than inventing a start or resetting the simulation.
            db.execute(
                """INSERT OR IGNORE INTO demo_replay_run_periods
                SELECT run_id,at,0 FROM demo_replay_runs"""
            )

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30, uri=True)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        db.execute(
            "ATTACH DATABASE ? AS archive", (f"{self.source_path.as_uri()}?mode=ro",)
        )
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _index_source(db, fingerprint):
        # Multiple archive winners would be ambiguous. Never choose one by
        # arbitrary row order; omit that lifecycle instead.
        db.execute(
            """INSERT INTO demo_replay_accepts
          SELECT b.order_id,b.driver_id,b.bid_ts,b.accept_ts,b.done_ts,b.bid_price,b.pickup_m,b.pickup_s
          FROM archive.bids b JOIN archive.orders o ON o.order_id=b.order_id
          WHERE o.status<>'cancelled' AND b.accept_ts IS NOT NULL AND b.accept_ts>=o.created_ts
          AND (b.done_ts IS NULL OR b.done_ts>=b.accept_ts)
          AND (SELECT COUNT(*) FROM archive.bids x WHERE x.order_id=b.order_id AND x.accept_ts IS NOT NULL)=1"""
        )
        db.execute(
            """INSERT INTO demo_replay_lifecycles
          SELECT o.order_id,o.created_ts,o.from_zone,
            CASE WHEN o.status='cancelled' THEN o.updated_ts ELSE a.done_ts END,
            o.status,a.accept_ts,a.driver_id
          FROM archive.orders o LEFT JOIN demo_replay_accepts a ON a.order_id=o.order_id
          WHERE o.status='completed' AND a.done_ts IS NOT NULL"""
        )
        db.execute(
            """INSERT INTO demo_replay_bid_events
          SELECT b.order_id,b.driver_id,b.bid_ts,b.bid_price FROM archive.bids b
          JOIN archive.orders o ON o.order_id=b.order_id WHERE o.status<>'cancelled'"""
        )
        row = db.execute(
            "SELECT COUNT(*) n,MIN(created_ts) start,MAX(created_ts) last_order FROM archive.orders"
        ).fetchone()
        if not row["n"]:
            raise DataError("Исходный архив не содержит заказов")
        known = db.execute(
            "SELECT COUNT(*),MAX(close_ts) FROM demo_replay_lifecycles"
        ).fetchone()
        end = max(row["last_order"], known[1] or row["last_order"])
        coverage = {
            "orders_total": row["n"],
            "orders_with_timed_lifecycle": known[0],
            "orders_with_unknown_lifecycle": row["n"] - known[0],
            "archive_acceptances": db.execute(
                "SELECT COUNT(*) FROM demo_replay_accepts"
            ).fetchone()[0],
        }
        bounds = {
            "start": row["start"],
            "end": end,
            "last_order_at": row["last_order"],
            "timezone": "Asia/Yakutsk",
            "coverage": coverage,
            "limitations": [
                "Заказы без точного времени завершения исключены из доступной ленты.",
                "В CSV нет непрерывных координат водителей; положение между событиями неизвестно.",
                "Для проигранных ставок не создаются отсутствующие времена отказа.",
            ],
        }
        db.executemany(
            "INSERT INTO demo_replay_meta VALUES(?,?)",
            [
                ("source_fingerprint", fingerprint),
                ("bounds", json.dumps(bounds, ensure_ascii=False)),
            ],
        )

    @staticmethod
    def _migrate_simulation_filter(db):
        """Versioned derived-cache policy, preserving clocks and claim audit.

        A cancelled order is excluded for its entire lifetime in this demo.
        The original source, production tables and trained model data remain
        unchanged. Reopening an older cache applies the policy transactionally.
        """
        version = db.execute(
            "SELECT value FROM demo_replay_meta WHERE key='simulation_filter_version'"
        ).fetchone()
        if version and version[0] == "2":
            return
        for table in (
            "demo_replay_accepts",
            "demo_replay_lifecycles",
            "demo_replay_bid_events",
        ):
            db.execute(
                f"DELETE FROM {table} WHERE order_id IN (SELECT order_id FROM archive.orders WHERE status='cancelled')"
            )
        bounds = json.loads(
            db.execute(
                "SELECT value FROM demo_replay_meta WHERE key='bounds'"
            ).fetchone()[0]
        )
        cancelled = db.execute(
            "SELECT COUNT(*) FROM archive.orders WHERE status='cancelled'"
        ).fetchone()[0]
        known = db.execute("SELECT COUNT(*) FROM demo_replay_lifecycles").fetchone()[0]
        coverage = bounds["coverage"]
        coverage.update(
            orders_with_timed_lifecycle=known,
            excluded_cancelled=cancelled,
            orders_with_unknown_lifecycle=coverage["orders_total"] - cancelled - known,
            archive_acceptances=db.execute(
                "SELECT COUNT(*) FROM demo_replay_accepts"
            ).fetchone()[0],
        )
        limitation = "Архивные отменённые заказы полностью исключены из этой симуляции; исходные данные и обучение моделей сохранены."
        if limitation not in bounds["limitations"]:
            bounds["limitations"].insert(0, limitation)
        db.execute(
            "UPDATE demo_replay_meta SET value=? WHERE key='bounds'",
            (json.dumps(bounds, ensure_ascii=False),),
        )
        db.execute(
            "INSERT OR REPLACE INTO demo_replay_meta VALUES('simulation_filter_version','2')"
        )

    def bounds(self):
        return json.loads(json.dumps(self._bounds))

    @staticmethod
    def _snapshot(db):
        return dict(
            db.execute(
                "SELECT r.* FROM demo_replay_runs r JOIN demo_replay_control c ON c.run_id=r.run_id WHERE c.id=1"
            ).fetchone()
        )

    def snapshot(self):
        with self.connect() as db:
            return self._snapshot(db)

    def _at(self, value):
        value = str(timestamp(value))
        if (
            not timestamp(self._bounds["start"])
            <= timestamp(value)
            <= timestamp(self._bounds["end"])
        ):
            raise DataError("Время находится вне диапазона исходного архива")
        return value

    @staticmethod
    def _new_run(db, at):
        run_id = uuid.uuid4().hex
        db.execute(
            "INSERT INTO demo_replay_runs VALUES(?,?,?)",
            (run_id, at, str(pd.Timestamp.now(tz="UTC"))),
        )
        db.execute("INSERT OR REPLACE INTO demo_replay_control VALUES(1,?)", (run_id,))
        db.execute("INSERT INTO demo_replay_run_periods VALUES(?,?,1)", (run_id, at))
        return CityReplay._snapshot(db)

    def seek(self, at):
        at = self._at(at)
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._new_run(db, at)

    def advance(self, at=None, *, seconds=None):
        if at is not None and seconds is not None:
            raise DataError("Укажите время или длительность, а не оба значения")
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self._snapshot(db)
            if seconds is not None:
                if not math.isfinite(float(seconds)) or float(seconds) < 0:
                    raise DataError(
                        "Длительность должна быть конечной и неотрицательной"
                    )
                at = timestamp(state["at"]) + pd.Timedelta(seconds=float(seconds))
            at = self._at(state["at"] if at is None else at)
            if timestamp(at) < timestamp(state["at"]):
                raise DataError(
                    "Для перехода назад используйте seek: он создаёт новый запуск"
                )
            db.execute(
                "UPDATE demo_replay_runs SET at=? WHERE run_id=?", (at, state["run_id"])
            )
            return self._snapshot(db)

    def _read_context(self, db, at):
        state = self._snapshot(db)
        at = state["at"] if at is None else self._at(at)
        if timestamp(at) > timestamp(state["at"]):
            raise DataError(
                "Нельзя читать события будущего относительно часов воспроизведения"
            )
        return state["run_id"], at

    @staticmethod
    def _claim_status(row, at):
        if row["done_ts"] and row["done_ts"] <= at:
            return "completed"
        if row.get("cancel_ts") and row["cancel_ts"] <= at:
            return "cancelled"
        if row.get("after_order_id") and (
            row.get("started_ts") is None or row["started_ts"] > at
        ):
            return "queued"
        return "accepted"

    def _order(self, db, order_id, run_id, at, *, include_excluded=False):
        found = db.execute(
            """SELECT o.*,a.driver_id archive_driver_id,a.accept_ts archive_accept_ts,
          a.done_ts archive_done_ts,a.bid_price archive_bid_price,a.pickup_m archive_pickup_m,
          a.pickup_s archive_pickup_s,l.close_ts,l.close_status
          FROM archive.orders o LEFT JOIN demo_replay_accepts a ON a.order_id=o.order_id
          LEFT JOIN demo_replay_lifecycles l ON l.order_id=o.order_id WHERE o.order_id=?""",
            (order_id,),
        ).fetchone()
        if not found or found["created_ts"] > at:
            return None
        row = dict(found)
        if row["status"] == "cancelled" and not include_excluded:
            return None
        row["excluded_from_replay"] = row["status"] == "cancelled"
        row["archive_status"] = row["status"]
        row["archive_final_price"] = row["final_price"]
        row["cancel_ts"] = (
            row["updated_ts"] if row["archive_status"] == "cancelled" else None
        )
        row["source_kind"] = "csv_timeline"
        row["source_order_id"] = row["order_id"]
        row["source_created_ts"] = row["created_ts"]
        row["lifecycle_complete"] = row["close_ts"] is not None
        row["status"] = "open" if row["lifecycle_complete"] else "unknown"
        row["assigned_driver_id"] = None
        row["final_price"] = None
        row["expires_ts"] = (
            min(value for value in (row["close_ts"], row["archive_accept_ts"]) if value)
            if row["lifecycle_complete"]
            else None
        )
        row["historical"] = 0
        claim = db.execute(
            """SELECT c.*,q.after_order_id,q.started_ts FROM demo_replay_claims c
            LEFT JOIN demo_replay_queue q ON q.run_id=c.run_id AND q.order_id=c.order_id
            WHERE c.run_id=? AND c.order_id=? AND c.claimed_ts<=?""",
            (run_id, order_id, at),
        ).fetchone()
        if claim:
            claim = dict(claim)
            claim["cancel_ts"] = row["cancel_ts"]
            row.update(
                status=self._claim_status(claim, at),
                assigned_driver_id=claim["driver_id"],
                claimed_ts=claim["started_ts"] or claim["claimed_ts"],
                reserved_ts=claim["claimed_ts"] if claim["after_order_id"] else None,
                queue_after_order_id=claim["after_order_id"],
                offered_price=claim["price"],
                replay_claim=True,
                replay_done_ts=claim["done_ts"],
                replay_pickup_km=claim["pickup_km"],
                replay_pickup_seconds=claim["pickup_seconds"],
            )
            row.update(
                driver_id=claim["driver_id"],
                price=claim["price"],
                claimed_at=claim["started_ts"] or claim["claimed_ts"],
                done_at=claim["done_ts"],
                pickup_km=claim["pickup_km"],
                pickup_seconds=claim["pickup_seconds"],
            )
            if row["status"] == "completed":
                row["final_price"] = claim["price"]
        elif row["close_ts"] and row["close_ts"] <= at:
            row["status"] = row["close_status"]
            row["assigned_driver_id"] = row["archive_driver_id"]
            row["final_price"] = row["archive_final_price"]
        elif row["archive_accept_ts"] and row["archive_accept_ts"] <= at:
            row["status"] = "accepted"
            row["assigned_driver_id"] = row["archive_driver_id"]
        return row

    def order(self, order_id, at=None):
        with self.connect() as db:
            run_id, at = self._read_context(db, at)
            return self._order(db, str(order_id), run_id, at)

    def orders(self, at=None, *, limit=200, zone=None, priority_zone=None):
        if limit is not None:
            limit = max(0, min(int(limit), 10000))
        with self.connect() as db:
            run_id, at = self._read_context(db, at)
            where = "l.created_ts<=? AND l.close_ts>? AND (l.accept_ts IS NULL OR l.accept_ts>?)"
            params = [at, at, at]
            if zone is not None:
                where += " AND l.from_zone=?"
                params.append(str(zone))
            params.extend([run_id, at])
            priority = ""
            if priority_zone is not None:
                priority = "CASE WHEN l.from_zone=? THEN 0 ELSE 1 END,"
                params.append(str(priority_zone))
            limit_sql = ""
            if limit is not None:
                limit_sql = " LIMIT ?"
                params.append(limit)
            ids = db.execute(
                f"""SELECT l.order_id FROM demo_replay_lifecycles l WHERE {where}
              AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=? AND c.order_id=l.order_id AND c.claimed_ts<=?)
              ORDER BY {priority}l.created_ts DESC,l.order_id{limit_sql}""",
                params,
            )
            return [self._order(db, row[0], run_id, at) for row in ids.fetchall()]

    def claim(
        self,
        order_id,
        driver_id,
        price=None,
        *,
        pickup_km=None,
        pickup_seconds=None,
        after_order_id=None,
    ):
        driver_id = identifier(driver_id)
        order_id = identifier(order_id)
        for value in (pickup_km, pickup_seconds):
            if value is not None and (
                not math.isfinite(float(value)) or float(value) < 0
            ):
                raise DataError("Данные подачи должны быть неотрицательными")
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self._snapshot(db)
            at = state["at"]
            run_id = state["run_id"]
            row = self._order(db, order_id, run_id, at)
            if not row or row["status"] != "open" or not row["lifecycle_complete"]:
                raise DataError("Заказ уже недоступен в выбранный момент архива")
            active = db.execute(
                """SELECT c.*,q.after_order_id,q.started_ts,
                CASE WHEN l.close_status='cancelled' THEN l.close_ts END cancel_ts
              FROM demo_replay_claims c LEFT JOIN demo_replay_lifecycles l ON l.order_id=c.order_id
              LEFT JOIN demo_replay_queue q ON q.run_id=c.run_id AND q.order_id=c.order_id
              WHERE c.run_id=? AND c.driver_id=? AND c.claimed_ts<=?
              AND EXISTS(SELECT 1 FROM archive.orders o WHERE o.order_id=c.order_id AND o.status<>'cancelled')""",
                (run_id, driver_id, at),
            ).fetchall()
            active = [dict(item) for item in active]
            current = [
                item for item in active if self._claim_status(item, at) == "accepted"
            ]
            queued = [
                item for item in active if self._claim_status(item, at) == "queued"
            ]
            if after_order_id is not None:
                if len(current) != 1 or current[0]["order_id"] != str(after_order_id):
                    raise DataError("Текущая поездка уже изменилась")
                if queued:
                    raise DataError("Следующий заказ уже зарезервирован")
            elif current or queued:
                raise DataError("Водитель уже выполняет заказ в этом запуске")
            amount = row["passenger_price"] if price is None else float(price)
            if not math.isfinite(amount) or not 0 < amount <= 100000:
                raise DataError("Цена должна быть положительной и не больше 100000")
            db.execute(
                "INSERT INTO demo_replay_claims VALUES(?,?,?,?,?,?,?,NULL)",
                (run_id, order_id, driver_id, at, amount, pickup_km, pickup_seconds),
            )
            if after_order_id is not None:
                db.execute(
                    "INSERT INTO demo_replay_queue VALUES(?,?,?,?,NULL)",
                    (run_id, order_id, driver_id, str(after_order_id)),
                )
            return self._order(db, order_id, run_id, at)

    def complete(self, order_id, driver_id, at=None):
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            run_id, at = self._read_context(db, at)
            row = self._order(db, str(order_id), run_id, at)
            if (
                not row
                or not row.get("replay_claim")
                or row["assigned_driver_id"] != str(driver_id)
            ):
                raise DataError("Заказ не принят этим водителем в текущем запуске")
            if row["status"] == "completed":
                return row
            if row["status"] != "accepted":
                raise DataError("Отменённый заказ нельзя завершить")
            db.execute(
                "UPDATE demo_replay_claims SET done_ts=? WHERE run_id=? AND order_id=?",
                (at, run_id, str(order_id)),
            )
            # A reservation steals the original NPC trip immediately, but its
            # travel and earnings start only after this passenger is dropped off.
            db.execute(
                """UPDATE demo_replay_queue SET started_ts=?
                WHERE run_id=? AND driver_id=? AND after_order_id=? AND started_ts IS NULL""",
                (at, run_id, str(driver_id), str(order_id)),
            )
            return self._order(db, str(order_id), run_id, at)

    def claims(self, driver_id=None, at=None, *, include_excluded=False):
        with self.connect() as db:
            run_id, at = self._read_context(db, at)
            where = "run_id=? AND claimed_ts<=?"
            params = [run_id, at]
            if driver_id is not None:
                where += " AND driver_id=?"
                params.append(str(driver_id))
            ids = db.execute(
                f"SELECT order_id FROM demo_replay_claims WHERE {where} ORDER BY claimed_ts",
                params,
            ).fetchall()
            rows = [
                self._order(db, row[0], run_id, at, include_excluded=include_excluded)
                for row in ids
            ]
            return [row for row in rows if row is not None]

    def stats(self):
        """Counts from known timestamps, without pretending to know city GPS."""
        with self.connect() as db:
            run_id, at = self._read_context(db, None)
            day_start = str(timestamp(at).normalize())
            params = {"run": run_id, "at": at, "day": day_start}
            open_count = db.execute(
                """SELECT COUNT(*) FROM demo_replay_lifecycles l
              WHERE l.created_ts<=:at AND l.close_ts>:at AND (l.accept_ts IS NULL OR l.accept_ts>:at)
              AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run AND c.order_id=l.order_id AND c.claimed_ts<=:at)""",
                params,
            ).fetchone()[0]
            active_npc = db.execute(
                """SELECT COUNT(*) FROM demo_replay_accepts a
              LEFT JOIN demo_replay_lifecycles l ON l.order_id=a.order_id
              WHERE a.accept_ts<=:at AND (l.close_ts IS NULL OR l.close_ts>:at)
              AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run AND c.order_id=a.order_id AND c.claimed_ts<=:at)""",
                params,
            ).fetchone()[0]
            taken_npc = db.execute(
                """SELECT COUNT(*) FROM demo_replay_accepts a
              WHERE a.accept_ts>=:day AND a.accept_ts<=:at
              AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run AND c.order_id=a.order_id AND c.claimed_ts<=:at)""",
                params,
            ).fetchone()[0]
            owned = db.execute(
                """SELECT c.*,q.after_order_id,q.started_ts,
                CASE WHEN l.close_status='cancelled' THEN l.close_ts END cancel_ts
              FROM demo_replay_claims c LEFT JOIN demo_replay_lifecycles l ON l.order_id=c.order_id
              LEFT JOIN demo_replay_queue q ON q.run_id=c.run_id AND q.order_id=c.order_id
              WHERE c.run_id=:run AND c.claimed_ts<=:at
              AND EXISTS(SELECT 1 FROM archive.orders o WHERE o.order_id=c.order_id AND o.status<>'cancelled')""",
                params,
            ).fetchall()
            active_owned = sum(
                self._claim_status(dict(row), at) == "accepted" for row in owned
            )
            return {
                "current_open_orders": open_count,
                "available_drivers": None,
                "active_trips": active_npc + active_owned,
                "queued_orders": sum(
                    self._claim_status(dict(row), at) == "queued" for row in owned
                ),
                "taken_by_other_drivers": taken_npc,
                "taken_by_user": len(owned),
                "taken_by_other_drivers_since": day_start,
                "excluded_unknown_lifecycle": self._bounds["coverage"][
                    "orders_with_unknown_lifecycle"
                ],
                "excluded_cancelled": self._bounds["coverage"]["excluded_cancelled"],
            }

    def events(self, since, until=None, *, limit=100):
        """Actual events in (since, until], with stolen NPC events suppressed.

        Decline/outbid/withdrawn resolutions are deliberately absent: CSV gives
        their final outcome but no exact resolution time. ``bid_submitted``
        contains only facts observable when the bid was submitted.
        """
        since = str(timestamp(since))
        limit = max(0, min(int(limit), 5000))
        with self.connect() as db:
            run_id, until = self._read_context(db, until)
            if timestamp(since) > timestamp(until):
                raise DataError("Начало интервала позже его конца")
            params = {"since": since, "until": until, "run": run_id, "limit": limit}
            rows = db.execute(
                """
              SELECT * FROM (
                SELECT created_ts at,'order_created' kind,order_id,NULL driver_id,passenger_price price FROM archive.orders
                  WHERE status<>'cancelled' AND created_ts>:since AND created_ts<=:until
                UNION ALL
                SELECT b.bid_ts,'bid_submitted',b.order_id,b.driver_id,b.bid_price FROM demo_replay_bid_events b
                  WHERE b.bid_ts>:since AND b.bid_ts<=:until
                  AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run AND c.order_id=b.order_id AND c.claimed_ts<=b.bid_ts)
                UNION ALL
                SELECT a.accept_ts,'order_accepted',a.order_id,a.driver_id,a.bid_price FROM demo_replay_accepts a
                  WHERE a.accept_ts>:since AND a.accept_ts<=:until
                  AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run AND c.order_id=a.order_id AND c.claimed_ts<=a.accept_ts)
                UNION ALL
                SELECT a.done_ts,'order_completed',a.order_id,a.driver_id,a.bid_price FROM demo_replay_accepts a
                  WHERE a.done_ts>:since AND a.done_ts<=:until
                  AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run AND c.order_id=a.order_id AND c.claimed_ts<=a.done_ts)
                UNION ALL
                SELECT l.close_ts,'order_cancelled',l.order_id,COALESCE(c.driver_id,l.driver_id),NULL FROM demo_replay_lifecycles l
                  LEFT JOIN demo_replay_claims c ON c.run_id=:run AND c.order_id=l.order_id AND c.claimed_ts<=l.close_ts
                  WHERE l.close_status='cancelled' AND l.close_ts>:since AND l.close_ts<=:until
                  AND (c.done_ts IS NULL OR c.done_ts>l.close_ts)
                UNION ALL
                SELECT c.claimed_ts,CASE WHEN q.order_id IS NULL THEN 'order_claimed' ELSE 'order_reserved' END,
                  c.order_id,c.driver_id,c.price FROM demo_replay_claims c
                  LEFT JOIN demo_replay_queue q ON q.run_id=c.run_id AND q.order_id=c.order_id
                  WHERE c.run_id=:run AND c.claimed_ts>:since AND c.claimed_ts<=:until
                  AND EXISTS(SELECT 1 FROM archive.orders o WHERE o.order_id=c.order_id AND o.status<>'cancelled')
                UNION ALL
                SELECT q.started_ts,'reserved_trip_started',c.order_id,c.driver_id,c.price FROM demo_replay_queue q
                  JOIN demo_replay_claims c ON c.run_id=q.run_id AND c.order_id=q.order_id
                  WHERE q.run_id=:run AND q.started_ts>:since AND q.started_ts<=:until
                UNION ALL
                SELECT c.done_ts,'claim_completed',c.order_id,c.driver_id,c.price FROM demo_replay_claims c
                  WHERE c.run_id=:run AND c.done_ts>:since AND c.done_ts<=:until
                  AND EXISTS(SELECT 1 FROM archive.orders o WHERE o.order_id=c.order_id AND o.status<>'cancelled')
              ) ORDER BY at,kind,order_id,driver_id LIMIT :limit""",
                params,
            ).fetchall()
            return [dict(row) for row in rows]

    def driver_state(self, driver_id, at=None):
        """Only timestamped facts; no invented GPS movements or replacement jobs."""
        driver_id = str(driver_id)
        with self.connect() as db:
            run_id, at = self._read_context(db, at)
            claims = db.execute(
                "SELECT order_id FROM demo_replay_claims WHERE run_id=? AND driver_id=? AND claimed_ts<=? ORDER BY claimed_ts DESC",
                (run_id, driver_id, at),
            ).fetchall()
            for claim in claims:
                order = self._order(db, claim[0], run_id, at)
                if order and order["status"] == "accepted":
                    return {
                        "driver_id": driver_id,
                        "at": at,
                        "status": "on_trip",
                        "order_id": order["order_id"],
                        "zone": None,
                        "source": "client_intervention",
                    }
            active = db.execute(
                """SELECT a.*,l.close_ts FROM demo_replay_accepts a
              LEFT JOIN demo_replay_lifecycles l ON l.order_id=a.order_id
              WHERE a.driver_id=? AND a.accept_ts<=? AND (l.close_ts IS NULL OR l.close_ts>?)
              AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=? AND c.order_id=a.order_id AND c.claimed_ts<=?)
              ORDER BY a.accept_ts DESC LIMIT 1""",
                (driver_id, at, at, run_id, at),
            ).fetchone()
            if active:
                return {
                    "driver_id": driver_id,
                    "at": at,
                    "status": "on_trip",
                    "order_id": active["order_id"],
                    "zone": None,
                    "source": "bids.csv",
                    "evidence_at": active["accept_ts"],
                }
            # A completed stolen trip must not teleport the original driver to
            # the passenger's destination. Keep only the last real dropoff.
            last_done = db.execute(
                """SELECT a.done_ts,o.to_zone FROM demo_replay_accepts a
              JOIN archive.orders o ON o.order_id=a.order_id WHERE a.driver_id=? AND a.done_ts<=?
              AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=? AND c.order_id=a.order_id AND c.claimed_ts<=a.done_ts)
              ORDER BY a.done_ts DESC LIMIT 1""",
                (driver_id, at, run_id),
            ).fetchone()
            shift = db.execute(
                "SELECT shift_start,shift_end FROM archive.shifts WHERE driver_id=? AND shift_start<=? ORDER BY shift_start DESC LIMIT 1",
                (driver_id, at),
            ).fetchone()
            stolen = db.execute(
                """SELECT a.order_id,c.claimed_ts,a.accept_ts FROM demo_replay_accepts a
              JOIN demo_replay_claims c ON c.order_id=a.order_id AND c.run_id=?
              WHERE a.driver_id=? AND c.driver_id<>? AND c.claimed_ts<=? ORDER BY c.claimed_ts DESC LIMIT 1""",
                (run_id, driver_id, driver_id, at),
            ).fetchone()
            waiting = False
            next_at = None
            if stolen:
                nxt = db.execute(
                    "SELECT MIN(bid_ts) FROM demo_replay_bid_events WHERE driver_id=? AND order_id<>? AND bid_ts>?",
                    (driver_id, stolen["order_id"], stolen["claimed_ts"]),
                ).fetchone()[0]
                waiting = nxt is None or nxt > at
                # Future event timestamp is scheduling metadata, not proof of
                # that event having happened. Client can hide this field.
                next_at = nxt
            status = (
                "offline"
                if shift and shift["shift_end"] <= at
                else "idle" if waiting else "available" if shift else "unknown"
            )
            return {
                "driver_id": driver_id,
                "at": at,
                "status": status,
                "order_id": None,
                "zone": last_done["to_zone"] if last_done else None,
                "zone_is_last_observation": True,
                "evidence_at": last_done["done_ts"] if last_done else None,
                "suppressed_order_id": stolen["order_id"] if waiting else None,
                "next_archive_bid_at": next_at if waiting else None,
                "source": "archive",
            }


# Descriptive alias for callers that prefer the generic engine name.
ReplayEngine = CityReplay
