"""Resolve spoken UI intentions against a frozen, driver-scoped screen snapshot.

This endpoint returns a plan. The existing atomic action endpoints remain the
only place that accepts orders, places prices or advances simulation time.
"""

from __future__ import annotations

from contextlib import closing
import json
import logging
import math
import sqlite3
import threading
import time
from typing import Literal

from fastapi import Depends
import pandas as pd
from pydantic import Field, model_validator

from ..data import timestamp
from .schemas import StrictModel
from .trip_logs import stage


LOG = logging.getLogger(__name__)
IDENTIFIER = r"^[A-Za-z0-9_.:-]{1,128}$"


class VisibleOrder(StrictModel):
    order_id: str = Field(pattern=IDENTIFIER)
    profitable: bool = False


class ScreenContext(StrictModel):
    run_id: str = Field(pattern=IDENTIFIER)
    screen: Literal["orders", "income", "priority", "payment", "zone", "trip", "details", "assistant"]
    orders: list[VisibleOrder] = Field(default_factory=list, max_length=2000)
    selected_order_id: str | None = Field(default=None, pattern=IDENTIFIER)
    current_order_id: str | None = Field(default=None, pattern=IDENTIFIER)
    queued_order_id: str | None = Field(default=None, pattern=IDENTIFIER)

    @model_validator(mode="after")
    def unique_order_ids(self):
        if len({item.order_id for item in self.orders}) != len(self.orders):
            raise ValueError("В снимке ленты не должно быть повторяющихся заказов")
        return self


class VoiceCommandRequest(StrictModel):
    text: str = Field(min_length=1, max_length=500)
    context: ScreenContext


class Unavailable(ValueError):
    """A harmless rejected plan with a short, speakable explanation."""


def _clarify(message, *, reason="context_changed"):
    return {"status": "clarify", "action": None, "reason": reason,
            "speech_text": message, "message": message}


def _target(command, context):
    selector = command.get("selector") or {"kind": "current"}
    kind = selector.get("kind")
    if kind == "ordinal":
        visible = [item for item in context.orders
                   if not selector.get("profitable") or item.profitable]
        index = selector.get("index")
        if not isinstance(index, int) or isinstance(index, bool) or not 1 <= index <= len(visible):
            raise Unavailable("Такого номера нет. Уточните заказ.")
        return visible[index - 1].order_id
    if kind == "next":
        if context.queued_order_id:
            return context.queued_order_id
        raise Unavailable("Следующего заказа нет.")
    if kind == "current":
        if context.screen in {"details", "assistant"} and context.selected_order_id:
            return context.selected_order_id
        if context.screen == "trip" and context.current_order_id:
            return context.current_order_id
        raise Unavailable("Назовите номер заказа.")
    if kind == "id":
        order_id = str(selector.get("order_id") or "")
        known = {item.order_id for item in context.orders}
        known.update((context.selected_order_id, context.current_order_id, context.queued_order_id))
        if order_id and order_id in known:
            return order_id
        raise Unavailable("Заказа на экране нет. Уточните номер.")
    raise Unavailable("Уточните заказ.")


class UiCommandPlanner:
    def __init__(self, runtime, router=None):
        self.runtime = runtime
        self.router = router
        self._router_init = threading.Lock()
        self._warmup_stop = threading.Event()
        self._warmup_thread = None
        self._warmup_state = "idle"
        self._warmup_error = None

    def _router(self):
        if self.router is None:
            with self._router_init:
                if self.router is None:
                    from .ui_commands import default_ui_router
                    self.router = default_ui_router()
        return self.router

    def start(self, *, enabled):
        """Use the shared encoder once, outside startup and HTTP worker threads."""
        if not enabled:
            self._warmup_state = "disabled"
            return
        if self._warmup_thread is not None and self._warmup_thread.is_alive() and not self._warmup_stop.is_set():
            return
        stopped = threading.Event()
        self._warmup_stop = stopped
        self._warmup_state = "loading"
        self._warmup_error = None

        def load():
            try:
                self._router().warmup()
            except Exception as exc:
                if not stopped.is_set():
                    # Health is public; do not expose model paths or exception payloads.
                    self._warmup_error = "semantic_model_unavailable"
                    self._warmup_state = "error"
                    LOG.warning("UI semantic warmup unavailable (%s)", type(exc).__name__)
            else:
                if not stopped.is_set():
                    self._warmup_state = "ready"

        self._warmup_thread = threading.Thread(target=load, name="ui-semantic-warmup", daemon=True)
        self._warmup_thread.start()

    def stop(self):
        self._warmup_stop.set()
        self._warmup_state = "closed"

    def status(self):
        ready = bool(getattr(self.router, "semantic_ready", False)) and not self._warmup_stop.is_set()
        return {"semantic_ready": ready,
                "semantic_loading": self._warmup_state == "loading" and not ready,
                "warmup": "ready" if ready else self._warmup_state,
                "error": None if ready else self._warmup_error}

    def _route(self, text):
        return self._router().route(text)

    def plan(self, driver, request):
        # Python 3.10/Windows monotonic() can have ~16 ms resolution. Use the
        # performance clock for stage timings; no command deadline is changed.
        started = time.perf_counter()
        with stage("voice_route"):
            command = self._route(request.text)
        route_ms = (time.perf_counter() - started) * 1000
        validation_started = time.perf_counter()
        if command.get("status") == "clarify":
            result = _clarify(command.get("message") or "Повторите одну команду.",
                              reason=command.get("reason", "ambiguous"))
        elif command.get("status") == "assistant" and "selector" not in command:
            result = {"status": "assistant", "action": None, "speech_text": ""}
        else:
            try:
                with stage("voice_context"):
                    advisory = command.get("status") == "assistant"
                    validation = ({**command, "status": "matched", "action": "open_order"}
                                  if advisory else command)
                    result = self._validate(driver, request.context, validation)
                    if advisory:
                        # Resolve against the captured screen and recheck availability,
                        # without opening or accepting anything. The client must use
                        # this exact ID for the subsequent advice request.
                        result.update(status="assistant", action=None, speech_text="",
                                      target_explicit=True)
            except Unavailable as exc:
                result = _clarify(str(exc))
            except sqlite3.Error:
                LOG.warning("Voice UI context temporarily unavailable", exc_info=True)
                result = _clarify("Экран недоступен. Повторите команду.",
                                  reason="temporarily_unavailable")
        result = {"order_id": None, "price": None, "price_mode": None,
                  "tab": None, "direction": None, "enabled": None,
                  "run_id": request.context.run_id, **result}
        result["timing"] = {
            "route_ms": round(route_ms, 3),
            "validation_ms": round((time.perf_counter() - validation_started) * 1000, 3),
            "total_ms": round((time.perf_counter() - started) * 1000, 3),
        }
        LOG.info("Voice UI plan driver=%s status=%s action=%s route_ms=%.1f validation_ms=%.1f total_ms=%.1f",
                 driver, result["status"], result.get("action"), result["timing"]["route_ms"],
                 result["timing"]["validation_ms"], result["timing"]["total_ms"])
        return result

    def _validate(self, driver, context, command):
        runtime = self.runtime
        if not hasattr(runtime, "engine"):
            raise Unavailable("Выберите городскую симуляцию для голосового управления.")
        if context.run_id != runtime.run_id:
            raise Unavailable("Период изменился. Обновите экран.")
        action = command.get("action")
        allowed = {"accept_order", "bid_order", "complete_trip", "skip_trip", "open_order",
                   "close", "navigate", "scroll", "notifications", "current_zone", "trip_info", "help"}
        if command.get("status") != "matched" or action not in allowed:
            raise Unavailable("Не понял действие. Повторите команду.")
        result = {"status": "matched", "action": action, "speech_text": ""}
        with closing(sqlite3.connect(runtime.engine.path.as_uri() + "?mode=ro", uri=True,
                                    timeout=0.25, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("ATTACH DATABASE ? AS archive", (runtime.engine.source_path.as_uri() + "?mode=ro",))
            db.execute("BEGIN")
            clock = db.execute("""SELECT r.run_id,r.at,p.start_at,m.value AS bounds
                FROM demo_replay_control c JOIN demo_replay_runs r ON r.run_id=c.run_id
                JOIN demo_replay_run_periods p ON p.run_id=r.run_id
                JOIN demo_replay_meta m ON m.key='bounds' WHERE c.id=1""").fetchone()
            if clock is None or clock["run_id"] != context.run_id:
                raise Unavailable("Период изменился. Обновите экран.")
            at = clock["at"]
            state = db.execute("""SELECT zone,status,order_id FROM demo_replay_client_states
                WHERE run_id=? AND driver_id=? AND at<=? ORDER BY at DESC LIMIT 1""",
                (context.run_id, driver, at)).fetchone()
            if state is None:
                raise Unavailable("Переподключитесь и повторите команду.")
            # Query only this driver's live claims; never scan/project the city.
            active_ids = db.execute("""SELECT c.order_id FROM demo_replay_claims c
                LEFT JOIN demo_replay_queue q ON q.run_id=c.run_id AND q.order_id=c.order_id
                JOIN archive.orders o ON o.order_id=c.order_id
                WHERE c.run_id=? AND c.driver_id=? AND c.claimed_ts<=?
                AND (c.done_ts IS NULL OR c.done_ts>?) AND o.status!='cancelled'
                AND (q.order_id IS NULL OR (q.started_ts IS NOT NULL AND q.started_ts<=?))
                ORDER BY c.claimed_ts DESC LIMIT 2""",
                (context.run_id, driver, at, at, at)).fetchall()
            if len(active_ids) > 1:
                raise Unavailable("Поездка изменилась. Обновите экран.")
            active_id = active_ids[0]["order_id"] if active_ids else None
            current = None
            if active_id:
                current = runtime.engine._order(db, active_id, context.run_id, at)
                if current is None or current["status"] != "accepted" or runtime._due(current) <= timestamp(at):
                    raise Unavailable("Поездка изменилась. Обновите экран.")
            if action in {"accept_order", "bid_order", "complete_trip", "skip_trip"}:
                bounds = json.loads(clock["bounds"])
                period_end = timestamp(clock["start_at"]).normalize() + pd.Timedelta(days=1, nanoseconds=-1)
                if timestamp(at) >= min(period_end, timestamp(bounds["end"])):
                    raise Unavailable("Сутки завершены. Выберите новый период.")
                if context.current_order_id != active_id:
                    raise Unavailable("Поездка изменилась. Обновите экран.")
            if action in {"accept_order", "bid_order", "open_order"}:
                order_id = _target(command, context)
                order = current if order_id == active_id else runtime.engine._order(db, order_id, context.run_id, at)
                own_trip = (order is not None and order.get("replay_claim")
                            and order.get("assigned_driver_id") == driver
                            and order["status"] in {"accepted", "queued"})
                if order is None or not (order["status"] == "open" or action == "open_order" and own_trip):
                    raise Unavailable("Заказ недоступен. Обновите ленту.")
                if action != "open_order" and (active_id or state["status"] != "available"):
                    raise Unavailable("Завершите поездку." if active_id else "Выйдите на линию.")
                result["order_id"] = order_id
                if action == "bid_order":
                    mode = command.get("price_mode")
                    price = command.get("price")
                    if mode not in {"explicit", "ai"} or mode == "explicit" and (
                        not isinstance(price, (int, float)) or isinstance(price, bool)
                        or not math.isfinite(price) or not 0 < price <= 100000
                        or abs(price * 100 - round(price * 100)) > 1e-7
                    ):
                        raise Unavailable("Назовите одну ставку в рублях.")
                    result.update(price_mode=mode, price=float(price) if mode == "explicit" else None)
                result["speech_text"] = "Открываю заказ." if action == "open_order" else ""
            elif action in {"complete_trip", "skip_trip"}:
                if current is None or context.screen not in {"trip", "details", "assistant"}:
                    raise Unavailable("Активной поездки на экране нет.")
                result["order_id"] = active_id
            elif action == "current_zone":
                result.update(zone=state["zone"], speech_text=f"Район {state['zone']}.")
            elif action == "trip_info":
                if current is None:
                    result["speech_text"] = "Активной поездки нет."
                else:
                    price = f"{current['offered_price']:.2f}".rstrip("0").rstrip(".").replace(".", ",")
                    remaining = max(0, math.ceil((runtime._due(current) - timestamp(at)).total_seconds() / 60))
                    result.update(order_id=active_id, remaining_minutes=remaining, speech_text=(
                        f"Район {current['from_zone']} в {current['to_zone']}, "
                        f"{price} рублей. Осталось {remaining} минут."))
            elif action == "navigate":
                tab = command.get("tab")
                if tab not in {"orders", "income", "priority", "payment", "zone"}:
                    raise Unavailable("Назовите раздел.")
                if active_id:
                    raise Unavailable("Сначала завершите поездку.")
                result["tab"] = tab
            elif action == "scroll":
                direction = command.get("direction")
                if direction not in {"up", "down"} or context.screen not in {"orders", "income"}:
                    raise Unavailable("Для прокрутки откройте заказы или доходы.")
                result["direction"] = direction
            elif action == "notifications":
                if not isinstance(command.get("enabled"), bool):
                    raise Unavailable("Уточните: включить или выключить уведомления.")
                result["enabled"] = command["enabled"]
            elif action == "close":
                if context.screen == "trip":
                    raise Unavailable("Сначала завершите поездку.")
                if context.screen not in {"details", "assistant", "zone"}:
                    raise Unavailable("Открытого окна нет.")
            elif action == "help":
                result["speech_text"] = "Прими заказ. Предложи цену. Заверши поездку."
                result["message"] = ("Могу принять заказ, предложить цену, открыть карточку, "
                                     "завершить поездку или назвать текущий район.")
        if runtime.run_id != context.run_id:
            raise Unavailable("Период изменился. Повторите команду.")
        return result


def install_ui_commands(app, runtime, driver, *, router=None):
    planner = UiCommandPlanner(runtime, router)
    app.state.ui_commands = planner

    @app.post("/demo/voice-command")
    def voice_command(request: VoiceCommandRequest, current=Depends(driver)):
        return planner.plan(current, request)
