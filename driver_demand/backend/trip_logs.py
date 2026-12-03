"""Bounded, driver-scoped trip diagnostics; never stores request/audio bodies."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import asyncio
import logging
import re
import time
from uuid import uuid4

from fastapi import HTTPException, Request
from pydantic import Field, field_validator

from .schemas import StrictModel

ID_PATTERN = r"^[A-Za-z0-9_.:-]{1,128}$"
OPERATIONS = {"accept", "complete", "skip", "assistant", "smart_reply", "trip_state", "speech", "voice_command"}
_active_trace = ContextVar("trip_trace", default=None)


def run_id(runtime):
    return str(getattr(runtime, "run_id", "legacy"))


def safe_detail(value):
    """Only short diagnostics, never headers, credentials, URLs or raw payloads."""
    text = " ".join(str(value or "").split())[:256]
    if re.search(r"(?i)(bearer|authorization|password|secret|token|pairing|api.?key|https?://|PRIVATE KEY|ghp_|github_pat_)", text):
        return "[redacted]"
    return text


class ClientTripEvent(StrictModel):
    event_id: str = Field(pattern=ID_PATTERN)
    trace_id: str = Field(pattern=ID_PATTERN)
    run_id: str = Field(pattern=ID_PATTERN)
    order_id: str = Field(pattern=ID_PATTERN)
    operation: str = Field(min_length=1, max_length=32)
    stage: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    elapsed_ms: float = Field(ge=0, le=86_400_000, allow_inf_nan=False)
    duration_ms: float | None = Field(default=None, ge=0, le=86_400_000, allow_inf_nan=False)
    status_code: int | None = Field(default=None, ge=100, le=599)
    detail: str | None = Field(default=None, max_length=256)

    @field_validator("operation")
    @classmethod
    def operation_known(cls, value):
        if value not in OPERATIONS:
            raise ValueError("Unsupported trip operation")
        return value


class ClientTripEvents(StrictModel):
    events: list[ClientTripEvent] = Field(min_length=1, max_length=64)


class TripLogs:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store
        with self.store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS demo_trip_logs(
                  seq INTEGER PRIMARY KEY AUTOINCREMENT,
                  event_id TEXT NOT NULL,trace_id TEXT NOT NULL,run_id TEXT NOT NULL,
                  driver_id TEXT NOT NULL,order_id TEXT NOT NULL,source TEXT NOT NULL,
                  stage TEXT NOT NULL,operation TEXT NOT NULL,recorded_at TEXT NOT NULL,
                  elapsed_ms REAL NOT NULL,duration_ms REAL,status_code INTEGER,detail TEXT NOT NULL,
                  UNIQUE(driver_id,event_id));
                CREATE INDEX IF NOT EXISTS trip_logs_scope
                  ON demo_trip_logs(run_id,driver_id,order_id,seq);
                CREATE INDEX IF NOT EXISTS trip_logs_trace
                  ON demo_trip_logs(run_id,driver_id,order_id,trace_id,source);
            """)

    def _insert(self, db, driver, source, item):
        return db.execute(
            """INSERT OR IGNORE INTO demo_trip_logs(event_id,trace_id,run_id,driver_id,order_id,
            source,stage,operation,recorded_at,elapsed_ms,duration_ms,status_code,detail)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (item["event_id"], item["trace_id"], item["run_id"], driver, item["order_id"],
             source, item["stage"], item["operation"], datetime.now(timezone.utc).isoformat(),
             round(item["elapsed_ms"], 3), item.get("duration_ms"), item.get("status_code"),
             safe_detail(item.get("detail"))),
        ).rowcount

    def record(self, trace, stage, *, duration_ms=None, status_code=None, detail=None):
        # Diagnostics must not turn a successfully committed trip into an HTTP failure.
        try:
            item = {**trace, "event_id": uuid4().hex, "stage": stage,
                    "elapsed_ms": max(0, (time.monotonic() - trace["started"]) * 1000),
                    "duration_ms": duration_ms, "status_code": status_code, "detail": detail}
            with self.store.connect() as db:
                self._insert(db, trace["driver_id"], "server", item)
        except Exception:
            logging.getLogger(__name__).exception("Trip diagnostic write failed")

    def _owned(self, db, driver, item):
        if hasattr(self.runtime, "engine"):
            return db.execute(
                "SELECT 1 FROM demo_replay_claims WHERE run_id=? AND driver_id=? AND order_id=?",
                (item.run_id, driver, item.order_id),
            ).fetchone() is not None
        return item.run_id == "legacy" and db.execute(
            "SELECT 1 FROM order_assignments WHERE driver_id=? AND order_id=?",
            (driver, item.order_id),
        ).fetchone() is not None

    def ingest(self, driver, events):
        accepted = 0
        with self.store.connect() as db:
            # Serialize quota checks with inserts, including concurrent uploads.
            db.execute("BEGIN IMMEDIATE")
            # Validate the whole batch before writing any event.
            for item in events:
                known = db.execute(
                    """SELECT 1 FROM demo_trip_logs WHERE run_id=? AND driver_id=? AND order_id=?
                    AND trace_id=? AND source='server' LIMIT 1""",
                    (item.run_id, driver, item.order_id, item.trace_id),
                ).fetchone()
                if not known and not self._owned(db, driver, item):
                    raise HTTPException(403, "Телеметрия относится к чужой или неизвестной поездке")
            for scope in {(item.run_id, item.order_id) for item in events}:
                existing = db.execute("""SELECT COUNT(*) FROM demo_trip_logs
                    WHERE run_id=? AND driver_id=? AND order_id=? AND source='client'""",
                    (scope[0], driver, scope[1])).fetchone()[0]
                new_ids = {item.event_id for item in events if (item.run_id, item.order_id) == scope
                           and not db.execute("SELECT 1 FROM demo_trip_logs WHERE driver_id=? AND event_id=?",
                                              (driver, item.event_id)).fetchone()}
                if existing + len(new_ids) > 10000:
                    raise HTTPException(429, "Достигнут лимит клиентских событий поездки")
            for item in events:
                accepted += self._insert(db, driver, "client", item.model_dump())
        return {"accepted": accepted, "duplicates": len(events) - accepted}

    def trip(self, order, driver, run):
        rt = self.runtime
        if hasattr(rt, "engine"):
            with rt.engine.connect() as db:
                valid_run = db.execute("SELECT at FROM demo_replay_runs WHERE run_id=?", (run,)).fetchone()
                if not valid_run:
                    raise HTTPException(404, "Запуск симуляции не найден")
                row = db.execute("""SELECT o.order_id,o.from_zone,o.to_zone,c.price accepted_price,
                    COALESCE(q.started_ts,c.claimed_ts) accepted_at,c.done_ts completed_at,
                    CASE WHEN c.done_ts IS NOT NULL THEN 'completed'
                         WHEN q.after_order_id IS NOT NULL AND q.started_ts IS NULL THEN 'queued'
                         ELSE 'accepted' END status,'app' source_kind
                    FROM demo_replay_claims c JOIN archive.orders o ON o.order_id=c.order_id
                    LEFT JOIN demo_replay_queue q ON q.run_id=c.run_id AND q.order_id=c.order_id
                    WHERE c.run_id=? AND c.driver_id=? AND c.order_id=?""", (run, driver, order)).fetchone()
                if not row:
                    row = db.execute("""SELECT o.order_id,o.from_zone,o.to_zone,a.bid_price accepted_price,
                        a.accept_ts accepted_at,a.done_ts completed_at,
                        CASE WHEN a.done_ts<=? THEN 'completed' WHEN a.accept_ts<=? THEN 'accepted' ELSE 'pending' END status,'csv' source_kind
                        FROM demo_replay_accepts a JOIN archive.orders o ON o.order_id=a.order_id
                        WHERE a.driver_id=? AND a.order_id=?""", (valid_run["at"], valid_run["at"], driver, order)).fetchone()
        else:
            row = None
            if run == "legacy":
                rows = self.store.rows("""SELECT o.order_id,o.from_zone,o.to_zone,o.final_price accepted_price,
                    NULL accepted_at,NULL completed_at,o.status,'app' source_kind FROM orders o
                    JOIN order_assignments a USING(order_id) WHERE a.driver_id=? AND o.order_id=?""", (driver, order))
                row = rows[0] if rows else None
        if not row:
            # Failed attempts still have their own trace, without revealing another driver's claim.
            found = self.store.rows("SELECT 1 FROM demo_trip_logs WHERE run_id=? AND driver_id=? AND order_id=? LIMIT 1", (run, driver, order))
            if not found:
                raise HTTPException(404, "Поездка не найдена")
            row = {"order_id": order, "from_zone": None, "to_zone": None,
                   "accepted_price": None, "accepted_at": None, "completed_at": None,
                   "status": "attempt", "source_kind": "app"}
        return {**dict(row), "run_id": run, "driver_id": driver}

    def report(self, order, driver, run):
        trip = self.trip(order, driver, run)
        rows = self.store.rows("""SELECT * FROM demo_trip_logs WHERE run_id=? AND driver_id=? AND order_id=?
            ORDER BY seq DESC LIMIT 2001""", (run, driver, order))
        truncated = len(rows) > 2000
        rows = list(reversed(rows[:2000]))
        events = [{k: v for k, v in row.items() if k != "seq"} for row in rows]
        summary = {"event_count": len(events), "client_events": sum(e["source"] == "client" for e in events),
                   "server_events": sum(e["source"] == "server" for e in events),
                   "trace_count": len({e["trace_id"] for e in events}),
                   "first_recorded_at": events[0]["recorded_at"] if events else None,
                   "last_recorded_at": events[-1]["recorded_at"] if events else None,
                   "max_elapsed_ms": max((e["elapsed_ms"] for e in events), default=0),
                   "max_duration_ms": max((e["duration_ms"] or 0 for e in events), default=0)}
        return {"trip": trip, "events": events, "summary": summary, "truncated": truncated}


@contextmanager
def stage(name):
    context = _active_trace.get()
    started = time.monotonic()
    if context:
        logs, trace = context
        if trace["run_id"] != run_id(logs.runtime):
            raise HTTPException(409, "Период симуляции изменился")
        logs.record(trace, name + "_started")
    try:
        yield
    finally:
        if context:
            logs.record(trace, name + "_finished", duration_ms=round((time.monotonic() - started) * 1000, 3))


def install_trip_tracing(app, runtime):
    logs = TripLogs(runtime)
    app.state.trip_logs = logs

    def authenticated_driver(authorization):
        kind, _, token = authorization.partition(" ")
        driver = runtime.store.authenticate(token) if kind.lower() == "bearer" and token else None
        return driver if driver and runtime.store.rows("SELECT 1 FROM demo_drivers WHERE driver_id=?", (driver,)) else None

    def active_order_id(driver):
        with runtime.lock:
            current = runtime.active_order(driver)
            return current["order_id"] if current else ""

    @app.middleware("http")
    async def trace_request(request: Request, call_next):
        path = request.url.path
        if path == "/demo/telemetry":
            from fastapi.responses import JSONResponse
            data = bytearray()
            async for chunk in request.stream():
                data.extend(chunk)
                if len(data) > 65536:
                    return JSONResponse({"detail": "Телеметрия не должна превышать 64 КиБ"}, status_code=413)
            request._body = bytes(data)
            return await call_next(request)
        matched = re.fullmatch(r"/demo/orders/([^/]+)/(accept|complete|skip)", path)
        operation = matched[2] if matched else "assistant" if path == "/me/assistant" else "smart_reply" if re.fullmatch(r"/demo/smart-offer/[^/]+/respond", path) else "trip_state" if path == "/demo/trip-state" else "speech" if path == "/me/speech" else "voice_command" if path == "/demo/voice-command" else None
        if operation is None:
            return await call_next(request)
        supplied_trace = request.headers.get("x-trace-id", "")
        # Routine recovery polling must not create an endless diagnostic history.
        if operation in {"trip_state", "speech", "voice_command"} and not re.fullmatch(ID_PATTERN, supplied_trace):
            return await call_next(request)
        driver = await asyncio.to_thread(authenticated_driver, request.headers.get("authorization", ""))
        if not driver:
            return await call_next(request)
        order = matched[1] if matched else request.headers.get("x-trip-order-id", "")
        if not order and operation == "assistant":
            try:
                body = await request.json()
                order = str(body.get("order_id") or "") if isinstance(body, dict) else ""
            except (ValueError, UnicodeError):
                pass
        if not order and operation in {"smart_reply", "trip_state"}:
            order = await asyncio.to_thread(active_order_id, driver)
        if not re.fullmatch(ID_PATTERN, order):
            return await call_next(request)
        supplied_run = request.headers.get("x-simulation-run-id", "")
        current_run = run_id(runtime)
        if supplied_run and supplied_run != current_run:
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail": "Период симуляции изменился"}, status_code=409)
        trace = {"trace_id": supplied_trace if re.fullmatch(ID_PATTERN, supplied_trace) else uuid4().hex,
                 "run_id": current_run, "driver_id": driver, "order_id": order,
                 "operation": operation, "started": time.monotonic()}
        handle = _active_trace.set((logs, trace))
        await asyncio.to_thread(logs.record, trace, "http_received")
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Trace-Id"] = trace["trace_id"]
            return response
        finally:
            await asyncio.to_thread(logs.record, trace, "http_response_ready", status_code=status,
                                    duration_ms=round((time.monotonic() - trace["started"]) * 1000, 3))
            _active_trace.reset(handle)
