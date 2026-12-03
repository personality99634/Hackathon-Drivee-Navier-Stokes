"""Bounded diagnostics for recorded demo trips, separate from city data and speech.

A server response establishes trace ownership. A client cannot attach its event
to another order by supplying headers. Unknown voice targets are bound after
command resolution, retaining the original monotonic request timestamps.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from contextlib import contextmanager
from datetime import datetime, timezone
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .trip_logs import ID_PATTERN


_active = ContextVar('recorded_trip_trace', default=None)
LOG = logging.getLogger(__name__)


class RecordedTripLogs:
    def __init__(self, assistant, output, *, max_client_per_order=10000, max_events_per_run=100000):
        self.assistant = assistant
        self.runtime = assistant.runtime
        self.output = Path(output)
        self.max_client_per_order = max_client_per_order
        self.max_events_per_run = max_events_per_run
        self.lock = threading.RLock()
        self.initialized = set()

    def path(self, run):
        if not isinstance(run, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', run):
            raise HTTPException(409, 'Прогон записи не запущен.')
        return self.output / run / 'trip-logs.sqlite3'

    @contextmanager
    def _connect(self, run):
        path = self.path(run)
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=2)
        db.row_factory = sqlite3.Row
        if path not in self.initialized:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS trace_owners(
                  run_id TEXT,driver_id TEXT,trace_id TEXT,order_id TEXT,
                  PRIMARY KEY(run_id,driver_id,trace_id));
                CREATE TABLE IF NOT EXISTS trip_events(
                  seq INTEGER PRIMARY KEY AUTOINCREMENT,event_id TEXT NOT NULL,
                  trace_id TEXT NOT NULL,run_id TEXT NOT NULL,driver_id TEXT NOT NULL,
                  order_id TEXT NOT NULL,source TEXT NOT NULL,stage TEXT NOT NULL,
                  operation TEXT NOT NULL,recorded_at TEXT NOT NULL,elapsed_ms REAL NOT NULL,
                  duration_ms REAL,status_code INTEGER,detail TEXT NOT NULL,
                  UNIQUE(driver_id,event_id));
                CREATE INDEX IF NOT EXISTS recorded_trip_scope
                  ON trip_events(run_id,driver_id,order_id,seq);
            ''')
            self.initialized.add(path)
        try:
            with db:
                yield db
        finally:
            db.close()

    def _scope(self, driver, run):
        state = self.runtime.snapshot()
        if run != state['run_id'] or driver != state['driver_id'] or not run:
            raise HTTPException(409, 'Прогон или водитель записи изменился.')
        return state

    def _order(self, identity, state):
        trips = self.assistant.trips.snapshot()
        for row in [trips['active_order'], trips['queued_order'], *trips['completed_orders']]:
            if row and row['order_id'] == identity:
                result = dict(row, accepted_at=row.get('started_ts') or row.get('accepted_ts'),
                              completed_at=row.get('done_ts'), driver_id=state['driver_id'], run_id=state['run_id'])
                # The shared viewer labels done_ts as an archival CSV outcome.
                # These are explicit demo completions, so use its neutral field.
                result.pop('done_ts', None)
                return result
        # Only the observed prefix, never the recording's future order catalogue.
        row = next((o for o in state['known_orders'] if o['order_id'] == identity), None)
        if row:
            return dict(row, status='attempt', source_kind='recorded_counterfactual',
                        driver_id=state['driver_id'], run_id=state['run_id'],
                        accepted_price=None, accepted_at=None, completed_at=None)
        return None

    @staticmethod
    def _insert(db, driver, source, item):
        # Free-form detail is deliberately discarded: no text, audio, URLs,
        # request bodies, authorization values, or exception messages are saved.
        return db.execute('''INSERT OR IGNORE INTO trip_events
            (event_id,trace_id,run_id,driver_id,order_id,source,stage,operation,
             recorded_at,elapsed_ms,duration_ms,status_code,detail)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (item['event_id'], item['trace_id'], item['run_id'], driver, item['order_id'],
             source, item['stage'], item['operation'], item.get('recorded_at') or datetime.now(timezone.utc).isoformat(),
             round(item['elapsed_ms'], 3), item.get('duration_ms'), item.get('status_code'), '')).rowcount

    def begin(self, driver, trace_id, operation):
        state = self.runtime.snapshot()
        return {'trace_id': trace_id, 'run_id': state['run_id'], 'driver_id': driver,
                'order_id': '', 'operation': operation, 'started': time.monotonic(), 'pending': []}

    def bind(self, trace, identity):
        """Only called with a target resolved by server code, never a client event."""
        try:
            if not isinstance(identity, str) or not re.fullmatch(ID_PATTERN, identity):
                return False
            state = self._scope(trace['driver_id'], trace['run_id'])
            if self._order(identity, state) is None or trace['order_id'] not in ('', identity):
                return False
            with self.lock, self._connect(trace['run_id']) as db:
                db.execute('BEGIN IMMEDIATE')
                old = db.execute('SELECT order_id FROM trace_owners WHERE run_id=? AND driver_id=? AND trace_id=?',
                    (trace['run_id'], trace['driver_id'], trace['trace_id'])).fetchone()
                if old and old['order_id'] != identity:
                    return False
                count = db.execute('SELECT COUNT(*) FROM trip_events').fetchone()[0]
                owners = db.execute('SELECT COUNT(*) FROM trace_owners').fetchone()[0]
                if (count >= self.max_events_per_run or count + len(trace['pending']) > self.max_events_per_run
                        or not old and owners >= self.max_events_per_run):
                    return False
                db.execute('INSERT OR IGNORE INTO trace_owners VALUES(?,?,?,?)',
                    (trace['run_id'], trace['driver_id'], trace['trace_id'], identity))
                trace['order_id'] = identity
                for item in trace['pending']:
                    self._insert(db, trace['driver_id'], 'server', dict(item, order_id=identity))
                trace['pending'].clear()
            return True
        except Exception:
            LOG.warning('Recorded diagnostic binding failed', exc_info=False)
            return False

    def record(self, trace, stage, *, duration_ms=None, status_code=None):
        try:
            item = {key: trace[key] for key in ('trace_id', 'run_id', 'driver_id', 'order_id', 'operation')}
            item.update(event_id=uuid4().hex, stage=stage, recorded_at=datetime.now(timezone.utc).isoformat(),
                        elapsed_ms=max(0, (time.monotonic()-trace['started'])*1000),
                        duration_ms=duration_ms, status_code=status_code)
            if not trace['order_id']:
                if len(trace['pending']) < 20:
                    trace['pending'].append(item)
                return
            with self.lock, self._connect(trace['run_id']) as db:
                db.execute('BEGIN IMMEDIATE')
                count = db.execute('SELECT COUNT(*) FROM trip_events').fetchone()[0]
                if count < self.max_events_per_run:
                    self._insert(db, trace['driver_id'], 'server', item)
        except Exception:
            # A diagnostic failure must never change a committed trip response.
            LOG.warning('Recorded diagnostic write failed', exc_info=False)

    def ingest(self, driver, events):
        state = self._scope(driver, events[0].run_id)
        if any(e.run_id != state['run_id'] for e in events):
            raise HTTPException(409, 'Телеметрия относится к другому прогону.')
        with self.lock, self._connect(state['run_id']) as db:
            db.execute('BEGIN IMMEDIATE')
            for item in events:
                owner = db.execute('SELECT order_id FROM trace_owners WHERE run_id=? AND driver_id=? AND trace_id=?',
                    (item.run_id, driver, item.trace_id)).fetchone()
                if not owner or owner['order_id'] != item.order_id:
                    raise HTTPException(403, 'Сервер не подтвердил этот запрос и заказ.')
            new = {item.event_id: item for item in events if not db.execute(
                'SELECT 1 FROM trip_events WHERE driver_id=? AND event_id=?', (driver, item.event_id)).fetchone()}
            count = db.execute('SELECT COUNT(*) FROM trip_events').fetchone()[0]
            if count + len(new) > self.max_events_per_run:
                raise HTTPException(429, 'Достигнут лимит событий прогона.')
            for order in {item.order_id for item in new.values()}:
                count = db.execute("SELECT COUNT(*) FROM trip_events WHERE driver_id=? AND order_id=? AND source='client'",
                                   (driver, order)).fetchone()[0]
                if count + sum(item.order_id == order for item in new.values()) > self.max_client_per_order:
                    raise HTTPException(429, 'Достигнут лимит клиентских событий поездки.')
            accepted = sum(self._insert(db, driver, 'client', item.model_dump()) for item in events)
        return {'accepted': accepted, 'duplicates': len(events)-accepted}

    def report(self, identity, run):
        state = self._scope(self.runtime.metadata['driver_id'], run)
        trip = self._order(identity, state)
        if trip is None:
            raise HTTPException(404, 'Заказ ещё не наблюдался в этой записи.')
        with self.lock, self._connect(run) as db:
            rows = db.execute('SELECT * FROM trip_events WHERE driver_id=? AND order_id=? ORDER BY seq DESC LIMIT 2001',
                              (state['driver_id'], identity)).fetchall()
        events = [{k: row[k] for k in row.keys() if k != 'seq'} for row in reversed(rows[:2000])]
        summary = {'event_count': len(events), 'client_events': sum(e['source'] == 'client' for e in events),
                   'server_events': sum(e['source'] == 'server' for e in events),
                   'trace_count': len({e['trace_id'] for e in events}),
                   'first_recorded_at': events[0]['recorded_at'] if events else None,
                   'last_recorded_at': events[-1]['recorded_at'] if events else None,
                   'max_elapsed_ms': max((e['elapsed_ms'] for e in events), default=0),
                   'max_duration_ms': max((e['duration_ms'] or 0 for e in events), default=0)}
        return {'trip': trip, 'events': events, 'summary': summary, 'truncated': len(rows) > 2000}

    def trips(self, run):
        state = self._scope(self.runtime.metadata['driver_id'], run)
        values = self.assistant.trips.snapshot()
        rows = [r for r in [values['active_order'], values['queued_order'], *values['completed_orders']] if r]
        return {'run_id': run, 'driver_id': state['driver_id'], 'trips': rows}


def trace_result(result):
    """Preserve the resolved target and actual server stages for the active HTTP call."""
    active = _active.get()
    if not active:
        return result
    logs, trace = active
    identity = result.get('order_id')
    if not identity and isinstance(result.get('order'), dict):
        identity = result['order'].get('order_id')
    # Completion can promote a queued trip: diagnostics belong to the completed ID.
    if isinstance(result.get('completed_order'), dict):
        identity = result['completed_order'].get('order_id')
    if not identity and isinstance(result.get('trip_snapshot'), dict):
        active_order = result['trip_snapshot'].get('order')
        if isinstance(active_order, dict):
            identity = active_order.get('order_id')
    if identity:
        logs.bind(trace, str(identity))
    logs.record(trace, 'command_resolved')
    if result.get('status') in {'accepted', 'queued', 'completed', 'skipped', 'bid_submitted'}:
        logs.record(trace, 'action_applied')
    return result


def install_recorded_trip_tracing(app, assistant, output, authenticate):
    logs = RecordedTripLogs(assistant, output)
    app.state.recorded_trip_logs = logs

    @app.middleware('http')
    async def trace_request(request: Request, call_next):
        path = request.url.path
        if path == '/demo/telemetry':
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 65536:
                    return JSONResponse({'detail': 'Телеметрия не должна превышать 64 КиБ'}, status_code=413)
            request._body = bytes(body)
            return await call_next(request)
        matched = re.fullmatch(r'/demo/orders/([^/]+)/(accept|bid|complete|skip)', path)
        operation = ('accept' if matched[2] == 'bid' else matched[2]) if matched else (
            'voice_command' if path == '/demo/recorded/command' else
            'smart_reply' if re.fullmatch(r'/demo/smart-offer/[^/]+/respond', path) else None)
        if operation is None:
            return await call_next(request)
        try:
            driver = authenticate(request.headers.get('authorization', ''))
        except HTTPException:
            return await call_next(request)
        supplied = request.headers.get('x-trace-id', '')
        run = assistant.runtime.run_id
        supplied_run = request.headers.get('x-simulation-run-id', '')
        if supplied_run and supplied_run != run:
            return JSONResponse({'detail': 'Прогон записи изменился.'}, status_code=409)
        trace = logs.begin(driver, supplied if re.fullmatch(ID_PATTERN, supplied) else uuid4().hex, operation)
        # Path IDs are server route targets. Command headers are merely hints;
        # ordinal speech is bound only to the backend's resolved response ID.
        if matched and run:
            await asyncio.to_thread(logs.bind, trace, matched[1])
        token = _active.set((logs, trace))
        await asyncio.to_thread(logs.record, trace, 'http_received')
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers['X-Trace-Id'] = trace['trace_id']
            return response
        finally:
            await asyncio.to_thread(logs.record, trace, 'http_response_ready', status_code=status,
                duration_ms=round((time.monotonic()-trace['started'])*1000, 3))
            _active.reset(token)
    return logs
