"""Driver-only demonstration layer over the real forecasting backend.

Only a separate, marked database may be used. Orders replay source CSV rows;
IDs, times and trip outcomes are simulated. Neural responses use loaded models.
The shared clock advances on explicit simulation actions, never with wall time.
"""

from __future__ import annotations

import hmac
import json
from contextlib import closing
from pathlib import Path
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from threading import RLock
from typing import Literal

from fastapi import Depends, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
import pandas as pd
from pydantic import Field, model_validator

from ..data import DataError, identifier, timestamp
from .api import create_backend
from .archive_replay import load_archive_examples, select_examples
from .demo_map import DriverMap
from .order_feed import pickup_order_key, usable_pickup
from .schemas import (
    BidInput,
    DriverProfile,
    DriverState,
    OrderInput,
    OrderStatus,
    StrictModel,
)
from .storage import Store, dumps
from .trip_logs import ClientTripEvents, install_trip_tracing, stage


DEMO_SCHEMA = """
CREATE TABLE IF NOT EXISTS demo_drivers(
 driver_id TEXT PRIMARY KEY, scenario TEXT NOT NULL, last_dropoff_zone TEXT);
CREATE TABLE IF NOT EXISTS demo_order_display(order_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS demo_income_seed(driver_id TEXT NOT NULL, day TEXT NOT NULL,
 PRIMARY KEY(driver_id,day));
"""


class ConnectRequest(StrictModel):
    driver_id: str = Field(default="23357", min_length=1, max_length=20)
    pairing_code: str = Field(min_length=4, max_length=128)


class StateRequest(StrictModel):
    status: Literal["available", "offline", "break"]
    zone: str | None = None


class AcceptRequest(StrictModel):
    price: float | None = Field(default=None, gt=0, le=100000)
    run_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")


class TripActionRequest(StrictModel):
    run_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")


class SmartOfferRequest(StrictModel):
    action: Literal["accept", "bid", "skip"] | None = None
    price: float | None = Field(default=None, gt=0, le=100000)
    text: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def one_command(self):
        if self.text is not None:
            if self.action is not None or self.price is not None:
                raise ValueError("Передайте либо text, либо action с ценой")
        elif self.action is None:
            raise ValueError("Укажите команду или текст ответа")
        elif self.action == "bid":
            if self.price is None:
                raise ValueError("Для ставки нужна цена")
        elif self.price is not None:
            raise ValueError("Цена допускается только для своей ставки")
        if (
            self.price is not None
            and abs(self.price * 100 - round(self.price * 100)) > 1e-7
        ):
            raise ValueError("В цене допускается не больше двух знаков после запятой")
        return self


class NotificationsRequest(StrictModel):
    enabled: bool


class SimulationRequest(StrictModel):
    at: str | None = None
    running: bool | None = None
    speed: Literal[1, 10, 60] | None = None
    advance_seconds: int | None = Field(default=None, ge=1, le=86400)


class ScenarioRequest(StrictModel):
    scenario: Literal["normal", "long_shift", "after_dropoff", "daytime"]


def prepare_demo_database(source: str | Path, destination: str | Path) -> Path:
    """Snapshot SQLite consistently, never overwrite an unmarked database."""
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if source == destination:
        raise DataError("Демонстрационная база должна отличаться от исходной")
    if destination.exists():
        with closing(
            sqlite3.connect(f"{destination.as_uri()}?mode=ro", uri=True)
        ) as db:
            marked = db.execute(
                "SELECT value FROM metadata WHERE key='demo_simulator'"
            ).fetchone()
        if not marked or json.loads(marked[0]) is not True:
            raise DataError(
                "Существующая база не помечена как демонстрационная; выберите новый путь"
            )
        return destination
    if not source.is_file():
        raise DataError(f"Не найдена исходная база: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(
        destination.name + "." + secrets.token_hex(6) + ".creating"
    )
    try:
        with closing(
            sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)
        ) as original:
            with closing(sqlite3.connect(temporary)) as copy:
                original.backup(copy)
                with copy:
                    copy.execute(
                        "INSERT OR REPLACE INTO metadata VALUES('demo_simulator','true')"
                    )
                    copy.execute(
                        "INSERT OR REPLACE INTO metadata VALUES('demo_source',?)",
                        (dumps(str(source)),),
                    )
        # A fresh destination is required: no real database is replaced.
        temporary.rename(destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return destination


class DemoRuntime:
    def __init__(self, app, simulated_at):
        self.store = app.state.store
        self.assistant = app.state.assistant
        self.lock = RLock()
        with self.store.connect() as db:
            db.executescript(DEMO_SCHEMA)
        initial = timestamp(self.store.metadata("demo_clock", simulated_at))
        earliest = timestamp(self.assistant.pricing.artifact["available_from"])
        if initial < earliest:
            raise DataError(f"Демонстрационное время должно быть не раньше {earliest}")
        self._now = initial
        self.store.set_metadata("demo_clock", str(initial))
        self.assistant.now = self.now
        self.zones = [z for z in self.assistant.city.zones if z != "other"]
        self.origin = "1" if "1" in self.zones else self.zones[0]
        self.archive_examples = load_archive_examples(
            self.store.metadata("source"), self.zones
        )
        self.migrate_open_templates()
        self.ensure_orders()

    def now(self):
        with self.lock:
            return self._now

    def advance(self, target=None):
        # Called under lock by mutation endpoints. Unique state timestamps also
        # make repeated actions safe in a manually frozen demonstration.
        self._now = max(
            self._now + pd.Timedelta(seconds=1),
            timestamp(target) if target is not None else self._now,
        )
        self.store.set_metadata("demo_clock", str(self._now))
        return self._now

    def event_id(self, label):
        return "demo-" + label + "-" + secrets.token_hex(12)

    def put_state(self, driver, status, zone, at=None, order_id=None):
        if zone not in self.zones:
            raise DataError("Район отсутствует в обученной модели")
        self.store.add_state(
            driver,
            DriverState(
                event_id=self.event_id("state"),
                at=str(at if at is not None else self.now()),
                zone=zone,
                status=status,
                order_id=order_id,
            ),
        )

    def active_order(self, driver):
        rows = self.store.rows(
            """SELECT o.* FROM orders o JOIN order_assignments a USING(order_id)
                                JOIN demo_order_display d USING(order_id)
                                WHERE a.driver_id=? AND o.status='accepted' LIMIT 1""",
            (driver,),
        )
        return rows[0] if rows else None

    def trip_snapshot(self, driver, *, synchronize=True):
        """Compact legacy snapshot, without generating/ranking available orders."""
        with self.lock:
            session = {**self.session(driver), "run_id": "legacy"}
            order = self.active_order(driver)
            card = None
            if order:
                profile = self.store.profile(driver)
                bid = self.store.rows(
                    "SELECT accept_ts,pickup_m,pickup_s FROM bids WHERE order_id=? AND driver_id=? ORDER BY bid_ts DESC LIMIT 1",
                    (order["order_id"], driver),
                )
                pickup = bid[0] if bid else {}
                km = pickup.get("pickup_m")
                km = km / 1000 if km is not None else None
                minutes = pickup.get("pickup_s")
                minutes = minutes / 60 if minutes is not None else None
                price = order["final_price"] if order["final_price"] is not None else order["passenger_price"]
                busy = minutes + order["trip_duration_s"] / 60 if minutes is not None else None
                net = price
                hourly = net / max(busy / 60, 1 / 60) if net is not None and busy is not None else None
                display = self.store.rows("SELECT payload FROM demo_order_display WHERE order_id=?", (order["order_id"],))
                due = timestamp(pickup["accept_ts"]) + pd.Timedelta(seconds=(pickup.get("pickup_s") or 0) + order["trip_duration_s"]) if pickup.get("accept_ts") else None
                card = {**(json.loads(display[0]["payload"]) if display else {}),
                        "order_id": order["order_id"], "status": "accepted",
                        "from_zone": order["from_zone"], "to_zone": order["to_zone"],
                        "offered_price": price, "pickup_km": km, "pickup_minutes": minutes,
                        "trip_distance_km": order["trip_distance_m"] / 1000,
                        "trip_minutes": order["trip_duration_s"] / 60,
                        "estimated_dropoff_ts": str(due) if due is not None else None,
                        "ai_recommended_price": None, "ai_price_delta": None,
                        "profitable": bool(net > 0 and hourly is not None and km is not None and hourly >= profile.minimum_net_per_hour and km <= profile.max_pickup_km),
                        "estimated_net": round(net, 2) if net is not None else None,
                        "estimated_net_per_busy_hour": round(hourly, 2) if hourly is not None else None,
                        "estimated_revenue": round(price, 2),
                        "estimated_revenue_per_busy_hour": round(hourly, 2) if hourly is not None else None,
                        "income_basis": "gross_revenue",
                        "simulation": True}
            return {"session": session, "order": card, "run_id": "legacy"}

    def migrate_open_templates(self):
        """Retire only old unaccepted fabricated offers; preserve trips and clock."""
        rows = self.store.rows(
            """SELECT o.order_id,d.payload FROM orders o JOIN demo_order_display d USING(order_id)
                                  WHERE o.status='open' AND o.historical=0"""
        )
        for row in rows:
            if json.loads(row["payload"]).get("source_kind") != "csv_replay":
                self.store.update_order(
                    row["order_id"],
                    OrderStatus(
                        event_id=self.event_id("retire-template"),
                        at=str(self.now()),
                        status="cancelled",
                    ),
                )
                with self.store.connect() as db:
                    db.execute(
                        "UPDATE notifications SET expires_ts=? WHERE order_id=?",
                        (str(self.now()), row["order_id"]),
                    )
        self.store.set_metadata("demo_order_source", "csv_replay_v1")

    def new_order(self, example, created=None, expires=None):
        at = self.now()
        if isinstance(example, int):
            example = self.archive_examples[example % len(self.archive_examples)]
        # Replay IDs/times are separate from the archived order. All economics
        # and zone fields are copied exactly. No passenger identity is invented.
        key = str(9_000_000_000_000_000 + secrets.randbelow(999_999_999_999))
        row = OrderInput(
            order_id=key,
            created_ts=str(created if created is not None else at),
            from_zone=example["from_zone"],
            to_zone=example["to_zone"],
            trip_distance_m=example["trip_distance_m"],
            trip_duration_s=example["trip_duration_s"],
            passenger_price=example["passenger_price"],
            recommended_price=example["recommended_price"],
            passenger_id=None,
            expires_ts=str(
                expires if expires is not None else at + pd.Timedelta(minutes=30)
            ),
        )
        self.store.add_order(row)
        provenance = example["provenance"]
        display = dict(
            passenger_name="Архивный заказ " + provenance["source_order_id"],
            rating=None,
            rating_count=None,
            from_label=f"Район {row.from_zone} (Якутск)",
            to_label=f"Район {row.to_zone} (Якутск)",
            payment="Не указан",
            service="Заказ из CSV",
            provenance=provenance,
            **provenance,
            comment="Пример из orders.csv. Время, принятие и завершение поездки моделируются.",
        )
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO demo_order_display VALUES(?,?)", (key, dumps(display))
            )
        return row

    def ensure_orders(self, driver=None):
        at = self.now()
        rows = self.store.rows(
            """SELECT d.payload FROM orders o JOIN demo_order_display d USING(order_id)
                                  WHERE status='open' AND created_ts<=? AND expires_ts>?""",
            (str(at), str(at)),
        )
        if len(rows) >= 4:
            return
        if driver is None:
            drivers = self.store.rows(
                "SELECT driver_id FROM demo_drivers ORDER BY CASE WHEN driver_id='23357' THEN 0 ELSE 1 END,driver_id LIMIT 1"
            )
            driver = drivers[0]["driver_id"] if drivers else None
        if driver:
            profile = self.store.profile(driver)
            state = self.store.state(driver, at)
            origin = state["zone"] if state else profile.home_zone or self.origin
        else:
            profile = DriverProfile(home_zone=self.origin)
            origin = self.origin
        excluded = [json.loads(row["payload"]).get("source_order_id") for row in rows]
        examples = select_examples(
            self.archive_examples,
            self.assistant,
            profile,
            origin,
            at,
            count=8 - len(rows),
            excluded=excluded,
        )
        for example in examples:
            self.new_order(example)

    def seed_income(self, driver):
        at = self.now()
        day = str(at.date())
        if self.store.rows(
            "SELECT 1 FROM demo_income_seed WHERE driver_id=? AND day=?", (driver, day)
        ):
            return
        # Ensure a new driver has visible income rows, explicitly synthetic.
        available = (at - at.normalize()).total_seconds() / 60
        for index in range(3):
            done = at - pd.Timedelta(
                minutes=min(45 - index * 15, max(1, available - 1))
            )
            start = done - pd.Timedelta(minutes=10)
            order = self.new_order(
                index, created=start, expires=done + pd.Timedelta(minutes=1)
            )
            self.store.update_order(
                order.order_id,
                OrderStatus(
                    event_id=self.event_id("seed-trip"),
                    at=str(done),
                    status="completed",
                    driver_id=driver,
                    final_price=order.passenger_price,
                    pickup_km=0.6,
                ),
            )
        with self.store.connect() as db:
            db.execute("INSERT INTO demo_income_seed VALUES(?,?)", (driver, day))

    def connect(self, driver):
        with self.lock:
            now = self.advance()
            token = self.store.create_driver(
                driver, DriverProfile(home_zone=self.origin)
            )
            if not self.store.rows(
                "SELECT 1 FROM demo_drivers WHERE driver_id=?", (driver,)
            ):
                with self.store.connect() as db:
                    db.execute(
                        "INSERT INTO demo_drivers VALUES(?,'normal',NULL)", (driver,)
                    )
                self.put_state(
                    driver, "available", self.origin, at=now - pd.Timedelta(minutes=50)
                )
            state = self.store.state(driver, now)
            self.put_state(
                driver,
                state["status"] if state else "available",
                state["zone"] if state else self.origin,
                order_id=state["order_id"] if state else None,
            )
            self.seed_income(driver)
            self.ensure_orders(driver)
            return {
                "driver_id": driver,
                "access_token": token,
                "token_type": "bearer",
                "simulation": True,
            }

    def session(self, driver):
        with self.lock:
            now = self.now()
            state = self.store.state(driver, now)
            profile = self.store.profile(driver)
            row = self.store.rows(
                "SELECT * FROM demo_drivers WHERE driver_id=?", (driver,)
            )[0]
            active = self.active_order(driver)
            return dict(
                driver_id=driver,
                display_name="Водитель " + driver,
                role="Таксист / курьер",
                rating=5.0,
                rating_count=84,
                zone=state["zone"] if state else self.origin,
                status=state["status"] if state else "offline",
                simulated_at=str(now),
                shift_active_minutes=self.store.activity(driver, now)["active_minutes"],
                income_basis="gross_revenue",
                scenario=row["scenario"],
                run_id="legacy",
                simulation=True,
                notifications_enabled=profile.notifications_enabled,
                active_order_id=active["order_id"] if active else None,
                last_dropoff_zone=row["last_dropoff_zone"],
                model_warning="Заказы из CSV; время и поездки моделируются. Свежей городской ленты нет. Модель спроса пока не превзошла сезонный прогноз.",
            )

    def orders(self, driver):
        with self.lock:
            self.ensure_orders(driver)
            at = self.now()
            profile, state, zone, _ = self.assistant.context(driver, at)
            rows = self.store.rows(
                """SELECT o.*,d.payload,a.driver_id AS assigned_driver FROM orders o
                        JOIN demo_order_display d USING(order_id) LEFT JOIN order_assignments a USING(order_id)
                        WHERE (o.status='open' AND o.created_ts<=? AND o.expires_ts>?) OR (o.status='accepted' AND a.driver_id=?)
                        ORDER BY CASE WHEN o.status='accepted' THEN 0 ELSE 1 END, o.created_ts,o.order_id""",
                (str(at), str(at), driver),
            )
            pickups = {}
            for row in rows:
                destination = row["from_zone"]
                if destination not in pickups:
                    pickups[destination] = usable_pickup(
                        self.assistant.distance(zone, destination, profile)
                    )
            rows.sort(
                key=lambda row: (
                    row["status"] != "accepted",
                    *pickup_order_key(row, pickups[row["from_zone"]]),
                )
            )
            output = []
            for row in rows:
                km, minutes = pickups[row["from_zone"]]
                busy = minutes + row["trip_duration_s"] / 60 if km is not None else None
                price = (
                    row["final_price"]
                    if row["status"] == "accepted" and row["final_price"] is not None
                    else row["passenger_price"]
                )
                net = price
                hourly = net / max(busy / 60, 1 / 60) if busy is not None else None
                estimated_dropoff = (
                    at + pd.Timedelta(minutes=busy) if busy is not None else None
                )
                if row["status"] == "accepted":
                    bids = self.store.rows(
                        "SELECT accept_ts,pickup_s FROM bids WHERE order_id=? AND driver_id=? ORDER BY bid_ts DESC LIMIT 1",
                        (row["order_id"], driver),
                    )
                    if (
                        bids
                        and bids[0]["accept_ts"]
                        and bids[0]["pickup_s"] is not None
                    ):
                        estimated_dropoff = max(
                            at,
                            timestamp(bids[0]["accept_ts"])
                            + pd.Timedelta(
                                seconds=bids[0]["pickup_s"] + row["trip_duration_s"]
                            ),
                        )
                ai_quote = (
                    self.assistant.pricing.quote(row, profile, km, minutes, at)
                    if row["status"] == "open" and km is not None
                    else None
                )
                ai_price = ai_quote["recommended_price"] if ai_quote else None
                output.append(
                    {
                        **json.loads(row["payload"]),
                        "order_id": row["order_id"],
                        "from_zone": row["from_zone"],
                        "to_zone": row["to_zone"],
                        "trip_distance_km": row["trip_distance_m"] / 1000,
                        "trip_minutes": row["trip_duration_s"] / 60,
                        "pickup_km": round(km, 2) if km is not None else None,
                        "pickup_minutes": (
                            round(minutes, 2) if minutes is not None else None
                        ),
                        "estimated_dropoff_ts": (
                            str(estimated_dropoff)
                            if estimated_dropoff is not None
                            else None
                        ),
                        "offered_price": price,
                        "status": row["status"],
                        "ai_recommended_price": ai_price,
                        "ai_price_delta": (
                            round(ai_price - row["passenger_price"], 2)
                            if ai_price is not None
                            else None
                        ),
                        "ai_price_status": (
                            ai_quote["status"]
                            if ai_quote
                            else "unknown_pickup_distance"
                            if row["status"] == "open"
                            else "not_available_for_accepted_order"
                        ),
                        "profitable": bool(
                            hourly is not None
                            and net > 0
                            and hourly >= profile.minimum_net_per_hour
                            and km <= profile.max_pickup_km
                        ),
                        "estimated_net": round(net, 2) if net is not None else None,
                        "estimated_revenue": round(price, 2),
                        "estimated_revenue_per_busy_hour": (
                            round(hourly, 2) if hourly is not None else None
                        ),
                        "income_basis": "gross_revenue",
                        "estimated_net_per_busy_hour": (
                            round(hourly, 2) if hourly is not None else None
                        ),
                        "simulation": True,
                    }
                )
            return {
                "orders": output,
                "available_count": sum(row["status"] == "open" for row in rows),
                "sort": "pickup_distance_asc",
                "simulation": True,
                "simulated_at": str(at),
            }

    def income(self, driver):
        with self.lock:
            at = self.now()
            report = self.assistant.daily_report(driver, str(at.date()), at)
            rows = self.store.rows(
                """SELECT t.*,d.payload FROM trips t JOIN demo_order_display d USING(order_id)
                                    WHERE t.driver_id=? AND done_ts>=? AND done_ts<? ORDER BY done_ts DESC""",
                (driver, str(at.normalize()), str(at)),
            )
            trips = []
            for row in rows:
                display = json.loads(row["payload"])
                trips.append(
                    dict(
                        order_id=row["order_id"],
                        done_ts=row["done_ts"],
                        from_label=display["from_label"],
                        to_label=display["to_label"],
                        fare=row["fare"],
                        estimated_net=row["fare"],
                        gross_revenue=row["fare"],
                        service=display["service"],
                        payment=display["payment"],
                        simulation=True,
                    )
                )
            return dict(
                date=str(at.date()),
                gross_revenue=report["gross_revenue"],
                estimated_net=report["gross_revenue"],
                income_basis="gross_revenue",
                completed_rides=report["completed_rides"],
                trips=trips,
                report=report,
                simulation=True,
            )

    def set_state(self, driver, request):
        with self.lock:
            if self.active_order(driver):
                raise HTTPException(409, "Сначала завершите учебную поездку")
            current = self.session(driver)
            zone = (
                identifier(request.zone)
                if request.zone is not None
                else current["zone"]
            )
            if zone not in self.zones:
                raise DataError("Район отсутствует в обученной модели")
            self.advance()
            self.put_state(driver, request.status, zone)
            self.ensure_orders()
            return self.session(driver)

    def accept(self, driver, order_id, price):
        with self.lock:
            active = self.active_order(driver)
            if active:
                if active["order_id"] == order_id:
                    return {
                        "status": "accepted",
                        "order_id": order_id,
                        "simulated_acceptance": True,
                    }
                raise HTTPException(409, "Уже есть активная учебная поездка")
            state = self.session(driver)
            if state["status"] != "available":
                raise HTTPException(
                    409, "Для принятия заказа включите статус «Свободен»"
                )
            rows = self.store.rows(
                """SELECT o.* FROM orders o JOIN demo_order_display d USING(order_id)
                                      WHERE order_id=? AND status='open' AND created_ts<=? AND expires_ts>?""",
                (order_id, str(self.now()), str(self.now())),
            )
            if not rows:
                raise HTTPException(409, "Учебный заказ уже недоступен")
            order = rows[0]
            profile = self.store.profile(driver)
            km, minutes = usable_pickup(
                self.assistant.distance(state["zone"], order["from_zone"], profile)
            )
            if km is None:
                raise DataError("Неизвестно расстояние подачи")
            amount = float(price if price is not None else order["passenger_price"])
            at = self.advance()
            self.store.update_order(
                order_id,
                OrderStatus(
                    event_id=self.event_id("accept"),
                    at=str(at),
                    status="accepted",
                    driver_id=driver,
                    final_price=amount,
                ),
            )
            self.store.add_bid(
                BidInput(
                    event_id=self.event_id("bid"),
                    order_id=order_id,
                    driver_id=driver,
                    bid_ts=str(at),
                    bid_price=amount,
                    pickup_m=km * 1000,
                    pickup_s=minutes * 60,
                    accept_ts=str(at),
                )
            )
            self.put_state(driver, "on_trip", state["zone"], order_id=order_id)
            return dict(
                status="accepted",
                order_id=order_id,
                accepted_price=amount,
                simulated_acceptance=True,
                simulated_at=str(at),
            )

    def complete(self, driver, order_id):
        with self.lock:
            order = self.active_order(driver)
            if not order or order["order_id"] != order_id:
                raise HTTPException(409, "Этот заказ не назначен вам или уже завершён")
            bid = self.store.rows(
                "SELECT * FROM bids WHERE order_id=? AND driver_id=? ORDER BY bid_ts DESC LIMIT 1",
                (order_id, driver),
            )[0]
            done = self.advance(
                timestamp(bid["accept_ts"])
                + pd.Timedelta(seconds=bid["pickup_s"] + order["trip_duration_s"])
            )
            self.store.add_bid(
                BidInput(
                    event_id=self.event_id("bid-done"),
                    order_id=order_id,
                    driver_id=driver,
                    bid_ts=bid["bid_ts"],
                    bid_price=bid["bid_price"],
                    pickup_m=bid["pickup_m"],
                    pickup_s=bid["pickup_s"],
                    source=bid["source"],
                    outcome="done",
                    accept_ts=bid["accept_ts"],
                    done_ts=str(done),
                    resolved_ts=str(done),
                )
            )
            self.store.update_order(
                order_id,
                OrderStatus(
                    event_id=self.event_id("complete"),
                    at=str(done),
                    status="completed",
                    driver_id=driver,
                    final_price=bid["bid_price"],
                ),
            )
            self.put_state(driver, "available", order["to_zone"])
            with self.store.connect() as db:
                db.execute(
                    "UPDATE demo_drivers SET last_dropoff_zone=? WHERE driver_id=?",
                    (order["to_zone"], driver),
                )
            # The daily report uses an exclusive cutoff; move just beyond done.
            self.advance()
            self.ensure_orders()
            recommendation = self.assistant.zone_ranking(
                driver,
                self.now(),
                origin=order["to_zone"],
                available_from=self.now(),
                max_travel_minutes=15,
            )
            return dict(
                status="completed",
                order_id=order_id,
                simulated_at=str(self.now()),
                recommendation=recommendation,
                simulation=True,
            )

    def scenario(self, driver, scenario):
        with self.lock:
            if self.active_order(driver):
                raise HTTPException(
                    409, "Завершите учебную поездку перед сменой сценария"
                )
            now = self.now()
            origin = self.session(driver)["zone"]
            if scenario == "long_shift":
                self.advance()
                self.put_state(driver, "offline", origin)
                self.advance(self.now() + pd.Timedelta(minutes=31))
                self.put_state(driver, "available", origin)
                self.advance(self.now() + pd.Timedelta(hours=4, minutes=10))
                self.put_state(driver, "available", origin)
            else:
                hour = 14 if scenario == "daytime" else 1
                if scenario in ("normal", "daytime"):
                    target = now.normalize() + pd.Timedelta(hours=hour)
                    if target <= now + pd.Timedelta(minutes=31):
                        target += pd.Timedelta(days=1)
                    self.advance()
                    self.put_state(driver, "offline", origin)
                    self.advance(target)
                else:
                    self.advance()
                    origin = "53" if "53" in self.zones else self.zones[-1]
                    with self.store.connect() as db:
                        db.execute(
                            "UPDATE demo_drivers SET last_dropoff_zone=? WHERE driver_id=?",
                            (origin, driver),
                        )
                self.put_state(driver, "available", origin)
            with self.store.connect() as db:
                db.execute(
                    "UPDATE demo_drivers SET scenario=? WHERE driver_id=?",
                    (scenario, driver),
                )
            self.seed_income(driver)
            self.ensure_orders()
            return self.session(driver)


def create_demo_app(
    database,
    models,
    pairing_code,
    *,
    simulated_at="2025-12-22 01:00:00",
    worker_interval=1.0,
    apk_path=None,
    replay=False,
    replay_at=None,
    admin_key=None,
):
    if not pairing_code or len(pairing_code) < 4:
        raise DataError("Код подключения должен содержать хотя бы 4 символа")
    with closing(
        sqlite3.connect(f"{Path(database).resolve().as_uri()}?mode=ro", uri=True)
    ) as db:
        marker = db.execute(
            "SELECT value FROM metadata WHERE key='demo_simulator'"
        ).fetchone()
    if not marker or json.loads(marker[0]) is not True:
        raise DataError(
            "Нельзя запускать симулятор на исходной базе. Сначала создайте отдельную копию"
        )
    app = create_backend(
        database, models, secrets.token_urlsafe(36), worker_interval=worker_interval
    )
    app.title = "Driver AI — демонстрационный сервер"
    if replay:
        from .replay_runtime import ReplayRuntime

        runtime = ReplayRuntime(app, initial_at=replay_at)
    else:
        runtime = DemoRuntime(app, simulated_at)
    app.state.demo = runtime
    install_trip_tracing(app, runtime)
    app.state.demo_map = DriverMap(runtime)
    app.state.demo_client_seen = {}
    if admin_key:
        if not replay or len(admin_key) < 32:
            raise DataError(
                "Локальной панели нужен replay-режим и ключ не короче 32 символов"
            )
        from .demo_admin import install_admin

        install_admin(app, runtime, admin_key, pairing_code, models)

    def driver(authorization: str = Header(default="")):
        kind, _, token = authorization.partition(" ")
        value = (
            runtime.store.authenticate(token)
            if kind.lower() == "bearer" and token
            else None
        )
        if not value or not runtime.store.rows(
            "SELECT 1 FROM demo_drivers WHERE driver_id=?", (value,)
        ):
            raise HTTPException(401, "Нужно подключиться к демонстрационному серверу")
        app.state.demo_client_seen[value] = (
            time.monotonic(),
            datetime.now(timezone.utc).isoformat(),
        )
        return value

    from .ui_command_api import install_ui_commands

    install_ui_commands(app, runtime, driver)

    def require_run(request):
        # Called under the same runtime lock as the mutation. A voice plan must
        # never operate on a reused archive order ID after a simulation seek.
        selected = request.run_id if request is not None else None
        if selected is not None and selected != getattr(runtime, "run_id", "legacy"):
            raise HTTPException(409, "Период симуляции изменился. Обновите экран.")

    @app.post("/demo/connect")
    def connect(request: ConnectRequest):
        if not hmac.compare_digest(request.pairing_code, pairing_code):
            raise HTTPException(401, "Неверный код подключения")
        return runtime.connect(identifier(request.driver_id))

    @app.get("/demo/session")
    def session(current=Depends(driver)):
        return runtime.session(current)

    @app.get("/demo/trip-state")
    def trip_state(current=Depends(driver)):
        with stage("trip_snapshot"):
            return runtime.trip_snapshot(current)

    @app.post("/demo/telemetry")
    def telemetry(request: ClientTripEvents, current=Depends(driver)):
        return app.state.trip_logs.ingest(current, request.events)

    @app.get("/demo/map")
    def driver_map(current=Depends(driver)):
        return app.state.demo_map.snapshot(current)

    @app.post("/demo/notifications")
    def notifications(request: NotificationsRequest, current=Depends(driver)):
        with runtime.lock:
            profile = runtime.store.profile(current)
            runtime.store.update_profile(
                current,
                profile.model_copy(update={"notifications_enabled": request.enabled}),
            )
            if not request.enabled:
                if replay:
                    runtime.dismiss_smart_offer(current)
                with runtime.store.connect() as db:
                    db.execute(
                        "UPDATE notifications SET acknowledged_ts=? WHERE driver_id=?",
                        (str(runtime.now()), current),
                    )
            return runtime.session(current)

    @app.get("/demo/simulation")
    def simulation(current=Depends(driver)):
        if not replay:
            raise HTTPException(409, "Запустите сервер с воспроизведением архива")
        return runtime.simulation()

    @app.post("/demo/simulation")
    def control_simulation(request: SimulationRequest, current=Depends(driver)):
        if not replay:
            raise HTTPException(409, "Запустите сервер с воспроизведением архива")
        return runtime.control(request)

    @app.get("/demo/orders")
    def orders(current=Depends(driver)):
        return runtime.orders(current)

    @app.get("/demo/smart-offer")
    def smart_offer(current=Depends(driver)):
        if not replay:
            return {"offer": None, "queued_order": None}
        return runtime.smart_offer(current)

    @app.post("/demo/smart-offer/{offer_id}/respond")
    def smart_offer_response(
        offer_id: str, request: SmartOfferRequest, current=Depends(driver)
    ):
        if not replay:
            raise HTTPException(
                409, "Смарт-уведомления доступны в воспроизведении архива"
            )
        with stage("smart_reply_runtime"):
            return runtime.respond_smart_offer(current, offer_id, request)

    @app.get("/demo/income")
    def income(current=Depends(driver)):
        return runtime.income(current)

    @app.post("/demo/state")
    def state(request: StateRequest, current=Depends(driver)):
        return runtime.set_state(current, request)

    @app.post("/demo/orders/{order_id}/accept")
    def accept(order_id: str, request: AcceptRequest, current=Depends(driver)):
        with runtime.lock:
            require_run(request)
            with stage("accept_runtime"):
                result = runtime.accept(current, identifier(order_id), request.price)
            with stage("trip_snapshot"):
                result["trip_snapshot"] = runtime.trip_snapshot(current, synchronize=False)
            return result

    @app.post("/demo/orders/{order_id}/complete")
    def complete(order_id: str, request: TripActionRequest | None = None, current=Depends(driver)):
        with runtime.lock:
            require_run(request)
            with stage("complete_runtime"):
                result = runtime.complete(current, identifier(order_id))
            with stage("trip_snapshot"):
                result["trip_snapshot"] = runtime.trip_snapshot(current, synchronize=False)
            return result

    @app.post("/demo/orders/{order_id}/skip")
    def skip_order(order_id: str, request: TripActionRequest | None = None, current=Depends(driver)):
        if not replay:
            raise HTTPException(409, "Промотка доступна в воспроизведении архива")
        with runtime.lock:
            require_run(request)
            with stage("skip_runtime"):
                result = runtime.skip(current, identifier(order_id))
            with stage("trip_snapshot"):
                result["trip_snapshot"] = runtime.trip_snapshot(current, synchronize=False)
            return result

    @app.post("/demo/scenario")
    def scenario(request: ScenarioRequest, current=Depends(driver)):
        return runtime.scenario(current, request.scenario)

    @app.get("/demo/app.apk", include_in_schema=False)
    def apk():
        if not apk_path or not Path(apk_path).is_file():
            raise HTTPException(404, "APK ещё не собран на сервере")
        return FileResponse(
            apk_path,
            media_type="application/vnd.android.package-archive",
            filename="driver-ai-demo.apk",
        )

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def landing():
        return """<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Driver AI · демонстрация</title><body style="background:#343b45;color:white;font:18px sans-serif;padding:32px;max-width:700px;margin:auto">
        <h1>Driver AI</h1><p>Демонстрационный сервер помощника водителя.</p><p>Скачайте APK и подключитесь к адресу этого сервера.
        Код подключения показан в терминале на компьютере.</p><p><a style="color:#68c8ff" href="/demo/app.apk">Скачать Android-приложение</a></p>
        <p>Заказы и поездки учебные. Прогнозы рассчитывают модели проекта. Приложение не заказывает реальное такси.</p></body></html>"""

    return app
