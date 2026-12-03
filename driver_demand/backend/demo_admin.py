"""Local operator API. Never exposed through a driver's pairing code/token."""

from __future__ import annotations

from datetime import datetime, timezone
from contextlib import contextmanager
from functools import lru_cache
import hmac
import os
from pathlib import Path
import time

from fastapi import BackgroundTasks, Depends, Header, HTTPException, Request
import pandas as pd
from .demo_api import SimulationRequest
from .admin_analytics import (
    app_driver_record,
    archive_driver_detail,
    archive_throughput,
    completed_totals,
    open_orders,
    replay_period,
    waiting_drivers,
)


@contextmanager
def frozen_replay(runtime):
    """One sync, then keep all nested session/report reads at the same clock."""
    with runtime.lock:
        runtime._sync()
        previous = runtime._syncing
        runtime._syncing = True
        try:
            yield
        finally:
            runtime._syncing = previous


def install_admin(app, runtime, key, pairing_code, models):
    started = time.monotonic()
    root = Path(__file__).resolve().parents[2]
    model_files = []
    for name in ("city.pt", "pricing.pt"):
        path = Path(models).resolve() / name
        model_files.append(
            {
                "name": name,
                "path": str(path),
                "bytes": path.stat().st_size if path.is_file() else None,
            }
        )

    @lru_cache(maxsize=32)
    def archive_day(day):
        # The source archive is immutable for the lifetime of this runtime.
        # Cache by the selected date, never by current replay time or claims.
        start = pd.Timestamp(day).normalize()
        with runtime.engine.connect() as db:
            chart = archive_throughput(db, start, start + pd.Timedelta(days=1))
        return {**chart, "period_kind": "selected_day"}

    def operator(request: Request, x_demo_admin_key: str = Header(default="")):
        if not request.client or request.client.host not in {
            "127.0.0.1",
            "::1",
            "testclient",
        }:
            raise HTTPException(
                403, "Панель управления доступна только на компьютере сервера"
            )
        if not x_demo_admin_key or not hmac.compare_digest(x_demo_admin_key, key):
            raise HTTPException(401, "Нет доступа к панели управления")

    @app.get("/demo/admin/trips/{order_id}/logs", dependencies=[Depends(operator)], include_in_schema=False)
    def trip_logs(order_id: str, run_id: str, driver_id: str):
        return app.state.trip_logs.report(order_id, driver_id, run_id)

    @app.get(
        "/demo/admin/snapshot",
        dependencies=[Depends(operator)],
        include_in_schema=False,
    )
    def snapshot():
        with frozen_replay(runtime):
            simulation = runtime.simulation()
            at = runtime._at()
            clients = []
            for row in runtime.store.rows(
                "SELECT driver_id FROM demo_drivers ORDER BY driver_id"
            ):
                driver = row["driver_id"]
                state = runtime.session(driver)
                seen = app.state.demo_client_seen.get(driver)
                age = max(0, time.monotonic() - seen[0]) if seen else None
                totals = runtime.read_store.rows(
                    """SELECT COUNT(*) rides,COALESCE(SUM(fare),0) revenue
                    FROM trips WHERE driver_id=? AND done_ts>=? AND done_ts<=?""",
                    (driver, str(at.normalize()), str(at)),
                )[0]
                clients.append(
                    {
                        **state,
                        "last_seen": seen[1] if seen else None,
                        "seconds_since_request": (
                            round(age, 1) if age is not None else None
                        ),
                        "recently_seen": age is not None and age < 30,
                        "completed_today": totals["rides"],
                        "revenue_today": totals["revenue"],
                        "profile": runtime.store.profile(driver).model_dump(),
                    }
                )
            claims = runtime.engine.claims()
            with runtime.engine.connect() as db:
                period = replay_period(db, runtime.run_id, at)
                orders = open_orders(db, period)
                totals = completed_totals(db, period)
                drivers = waiting_drivers(db, runtime, period, clients, totals)
                chart = archive_day(str(pd.Timestamp(period["start"]).date()))
                npc = [
                    dict(row)
                    for row in db.execute(
                        """
                    SELECT a.order_id,a.driver_id,a.accept_ts,a.done_ts,a.bid_price,
                           o.from_zone,o.to_zone,o.trip_distance_m,o.trip_duration_s,
                           a.pickup_m,a.pickup_s,o.created_ts,o.passenger_price
                    FROM demo_replay_accepts a JOIN archive.orders o USING(order_id)
                    LEFT JOIN demo_replay_lifecycles l USING(order_id)
                    WHERE a.accept_ts<=:at AND (l.close_ts IS NULL OR l.close_ts>:at)
                    AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run
                      AND c.order_id=a.order_id AND c.claimed_ts<=:at)
                    ORDER BY a.accept_ts DESC LIMIT 500
                    """,
                        {"at": str(at), "run": runtime.run_id},
                    )
                ]
                # Aggregate all open orders, not just the displayed 500 rows.
                zones = [
                    dict(row)
                    for row in db.execute(
                        """
                    SELECT l.from_zone zone,COUNT(*) open_orders FROM demo_replay_lifecycles l
                    WHERE l.created_ts<=:at AND l.close_ts>:at
                      AND (l.accept_ts IS NULL OR l.accept_ts>:at)
                      AND NOT EXISTS(SELECT 1 FROM demo_replay_claims c WHERE c.run_id=:run
                        AND c.order_id=l.order_id AND c.claimed_ts<=:at)
                    GROUP BY l.from_zone ORDER BY open_orders DESC,l.from_zone
                    """,
                        {"at": str(at), "run": runtime.run_id},
                    )
                ]
            recent = runtime.engine.events(at - pd.Timedelta(minutes=5), limit=5000)
            simulation["stats"]["available_drivers"] = len(drivers)
            return {
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "server": {
                    "pid": os.getpid(),
                    "project": str(root),
                    "database": str(runtime.store.path),
                    "source_database": str(runtime.engine.source_path),
                    "uptime_seconds": round(time.monotonic() - started),
                    "pairing_code": pairing_code,
                    "models": model_files,
                    "voice_model_present": (
                        root / "artifacts/voice/vosk-model-small-ru-0.22/am/final.mdl"
                    ).is_file(),
                    "intent_model_present": (
                        root / "artifacts/intent-router/model.onnx"
                    ).is_file(),
                },
                "simulation": simulation,
                "coverage": runtime.bounds["coverage"],
                "clients": clients,
                "clients_recently_seen": sum(c["recently_seen"] for c in clients),
                "drivers": drivers,
                "drivers_total": len(drivers),
                "drivers_archive_total": sum(d["source"] == "archive" for d in drivers),
                "drivers_app_total": sum(d["source"] == "app" for d in drivers),
                "orders": orders,
                "orders_total": len(orders),
                "throughput": chart,
                "claims": claims[-500:],
                "claims_total": len(claims),
                "archive_active_trips": npc,
                "zones": zones,
                "events": recent[-500:],
                "event_window_minutes": 5,
                "event_window_truncated": len(recent) >= 5000,
                "limits": {
                    "orders": None,
                    "drivers": None,
                    "claims": 500,
                    "archive_active_trips": 500,
                    "events": 500,
                },
            }

    @app.get(
        "/demo/admin/drivers/{driver_id}",
        dependencies=[Depends(operator)],
        include_in_schema=False,
    )
    def driver_detail(driver_id: str):
        with frozen_replay(runtime):
            with runtime.engine.connect() as db:
                period = replay_period(db, runtime.run_id, runtime._at())
                totals = completed_totals(db, period)
                if runtime.store.rows(
                    "SELECT 1 FROM demo_drivers WHERE driver_id=?", (driver_id,)
                ):
                    session = runtime.session(driver_id)
                    record = app_driver_record(
                        {
                            **session,
                            "profile": runtime.store.profile(driver_id).model_dump(),
                        },
                        runtime,
                        period,
                        totals,
                    )
                    return {
                        "driver": record,
                        "session": session,
                        "orders": runtime.orders(driver_id),
                        "income": runtime.income(driver_id),
                        "notifications": runtime.notifications(
                            driver_id, runtime.now()
                        ),
                    }
                waiting = next(
                    (
                        r
                        for r in waiting_drivers(db, runtime, period, [], totals)
                        if r["driver_id"] == driver_id
                    ),
                    None,
                )
                details = archive_driver_detail(db, runtime, driver_id, period, waiting)
                if details is None:
                    raise HTTPException(
                        404, "Водитель отсутствует в текущей истории симуляции"
                    )
                return details

    @app.post(
        "/demo/admin/simulation",
        dependencies=[Depends(operator)],
        include_in_schema=False,
    )
    def control(request: SimulationRequest):
        return runtime.control(request)

    @app.post(
        "/demo/admin/shutdown",
        dependencies=[Depends(operator)],
        include_in_schema=False,
    )
    def shutdown(tasks: BackgroundTasks):
        callback = getattr(app.state, "request_shutdown", None)
        if callback is None:
            raise HTTPException(409, "Этот процесс запущен без управления остановкой")
        runtime.control(SimulationRequest(running=False))
        tasks.add_task(callback)
        return {"stopping": True, "run_id": runtime.run_id}
