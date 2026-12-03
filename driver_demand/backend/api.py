from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hmac
import json
import logging
from pathlib import Path
import sqlite3
import tempfile
import threading

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import Field
from starlette.background import BackgroundTask

from ..data import DataError, identifier, timestamp
from ..speech import synthesize
from .assistant import DriverAssistant
from .schemas import (
    AssistantQuery,
    BidInput,
    DriverProfile,
    DriverState,
    OrderInput,
    OrderStatus,
    StrictModel,
)
from .storage import Store
from .voice import register_voice_routes


class RegisterDriver(StrictModel):
    driver_id: str
    profile: DriverProfile = Field(default_factory=DriverProfile)


class Coverage(StrictModel):
    start: str
    end: str


class Feedback(StrictModel):
    decision: str


class SpeechRequest(StrictModel):
    text: str = Field(min_length=1, max_length=4000)


class _VoiceLifecycle:
    """Optional model preload uses its own thread, independent of request workers."""

    def __init__(self, sessions, enabled):
        self.sessions = sessions
        self.factory = sessions.recognizer_factory
        self.enabled = enabled
        self.stopped = threading.Event()
        self.thread = None
        self.state = "idle" if enabled else "disabled"
        self.error = None

    def start(self):
        warmup = getattr(self.factory, "warmup", None)
        if not self.enabled or not callable(warmup):
            if self.enabled:
                self.state = "lazy"
            return
        self.state = "loading"

        def load():
            try:
                warmup()
            except Exception as error:
                if not self.stopped.is_set():
                    self.error = str(getattr(error, "detail", error))[:512]
                    self.state = "error"
                    logging.getLogger(__name__).warning("Voice model warmup unavailable: %s", self.error)
            else:
                if not self.stopped.is_set():
                    self.state = "ready"

        # A long native model load must not hold notification threads or server shutdown.
        self.thread = threading.Thread(target=load, name="voice-warmup", daemon=True)
        self.thread.start()

    def stop(self):
        self.stopped.set()
        self.state = "closed"

    def status(self):
        status = getattr(self.factory, "status", None)
        result = {
            "engine": getattr(self.factory, "engine", "vosk"),
            "ready": getattr(self.factory, "model", None) is not None,
            "error": self.error,
        }
        if callable(status):
            try:
                snapshot = status()
                if isinstance(snapshot, dict):
                    result.update({key: snapshot[key] for key in result if key in snapshot})
            except Exception:
                result["ready"] = False
        result["ready"] = bool(result["ready"]) and not self.stopped.is_set()
        recovered = result["ready"] and not result["error"]
        if self.error and not result["error"] and not recovered:
            result["error"] = self.error
        result["warmup"] = (
            "closed" if self.stopped.is_set()
            else "ready" if recovered and self.state in {"loading", "error"}
            else self.state
        )
        return result


def create_backend(
    database,
    models,
    admin_key,
    timezone="Asia/Yakutsk",
    worker_interval=1.0,
    intent_router=None,
    voice_warmup=None,
):
    if not admin_key or len(admin_key) < 24:
        raise DataError(
            "Нужен административный ключ не короче 24 символов из переменной окружения"
        )
    store = Store(database)
    if store.metadata("import_status") in ("running", "failed"):
        raise DataError("Импорт базы не завершён")
    assistant = DriverAssistant(store, models, timezone, intent_router=intent_router)

    async def worker(stop):
        while not stop.is_set():
            try:
                await asyncio.to_thread(assistant.process_notifications)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Notification worker iteration failed"
                )
            try:
                await asyncio.wait_for(stop.wait(), timeout=worker_interval)
            except asyncio.TimeoutError:
                pass

    @asynccontextmanager
    async def lifespan(app):
        stop = asyncio.Event()
        task = None
        try:
            with store.connect() as db:
                db.execute("UPDATE jobs SET state='pending' WHERE state='processing'")
            app.state.voice_lifecycle.start()
            ui_commands = getattr(app.state, "ui_commands", None)
            if ui_commands is not None:
                ui_commands.start(enabled=app.state.voice_lifecycle.enabled)
            task = asyncio.create_task(worker(stop)) if worker_interval > 0 else None
            yield
        finally:
            stop.set()
            app.state.voice_lifecycle.stop()
            ui_commands = getattr(app.state, "ui_commands", None)
            if ui_commands is not None:
                ui_commands.stop()
            try:
                if task:
                    await task
            finally:
                await asyncio.to_thread(app.state.voice_sessions.shutdown)

    app = FastAPI(
        title="City Driver Assistant",
        version="0.2.0",
        lifespan=lifespan,
        description="Общий сервер заказов, прогнозов и персональных рекомендаций водителям",
    )
    app.state.store = store
    app.state.assistant = assistant

    @app.exception_handler(DataError)
    async def data_error(request, exc):
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(sqlite3.IntegrityError)
    async def conflict(request, exc):
        return JSONResponse(
            status_code=409,
            content={"detail": "Конфликт идентификаторов или состояния записи"},
        )

    def admin(x_admin_key: str = Header(default="")):
        if not hmac.compare_digest(x_admin_key, admin_key):
            raise HTTPException(401, "Invalid service credential")

    def current_driver(authorization: str = Header(default="")):
        kind, _, token = authorization.partition(" ")
        driver = (
            store.authenticate(token) if kind.lower() == "bearer" and token else None
        )
        if not driver:
            raise HTTPException(401, "Invalid driver credential")
        return driver

    def validate_smart_voice(driver, offer_id):
        runtime = getattr(app.state, "demo", None)
        if runtime is None or not hasattr(runtime, "validate_smart_offer"):
            raise HTTPException(409, "Смарт-уведомление недоступно")
        return runtime.validate_smart_offer(driver, offer_id)

    sessions = register_voice_routes(
        app, current_driver, smart_offer_validator=validate_smart_voice
    )
    # worker_interval=0 is the existing offline/test mode; callers may explicitly opt in.
    app.state.voice_lifecycle = _VoiceLifecycle(
        sessions, worker_interval > 0 if voice_warmup is None else voice_warmup
    )

    @app.get("/health")
    def health():
        result = {
            "status": "ok",
            "models": ["city_demand", "bid_acceptance"],
            "timezone": timezone,
            "voice": app.state.voice_lifecycle.status(),
        }
        ui_commands = getattr(app.state, "ui_commands", None)
        if ui_commands is not None:
            result["ui_commands"] = ui_commands.status()
        return result

    @app.post("/admin/drivers", dependencies=[Depends(admin)])
    def register(request: RegisterDriver):
        driver = identifier(request.driver_id)
        return {
            "driver_id": driver,
            "access_token": store.create_driver(driver, request.profile),
            "token_type": "bearer",
        }

    @app.get("/admin/status", dependencies=[Depends(admin)])
    def status():
        return {
            "orders": store.rows("SELECT COUNT(*) AS n FROM orders")[0]["n"],
            "jobs": store.rows(
                "SELECT state,COUNT(*) AS count FROM jobs GROUP BY state"
            ),
            "import_counts": store.metadata("import_counts"),
            "city_training_end": assistant.city.artifact["train_end"],
        }

    @app.post("/events/orders", dependencies=[Depends(admin)])
    def order(request: OrderInput):
        return {"inserted": store.add_order(request), "order_id": request.order_id}

    @app.put("/events/orders/{order_id}", dependencies=[Depends(admin)])
    def order_status(order_id: str, request: OrderStatus):
        return {"updated": store.update_order(identifier(order_id), request)}

    @app.post("/events/bids", dependencies=[Depends(admin)])
    def bid(request: BidInput):
        return {"updated": store.add_bid(request)}

    @app.post("/events/coverage", dependencies=[Depends(admin)])
    def coverage(request: Coverage):
        store.add_coverage(request.start, request.end)
        return {
            "status": "recorded",
            "meaning": "Все городские заказы за указанный закрытый период доставлены",
        }

    @app.get("/me/profile")
    def profile(driver=Depends(current_driver)):
        return {"driver_id": driver, **store.profile(driver).model_dump()}

    @app.put("/me/profile")
    def update_profile(request: DriverProfile, driver=Depends(current_driver)):
        store.update_profile(driver, request)
        return request

    @app.post("/me/state")
    def driver_state(request: DriverState, driver=Depends(current_driver)):
        return {"inserted": store.add_state(driver, request)}

    @app.post("/me/assistant")
    def answer(request: AssistantQuery, driver=Depends(current_driver)):
        from .trip_logs import stage
        with stage("assistant_compute"):
            return assistant.answer(driver, request)

    @app.get("/me/forecast")
    def forecast(
        as_of: str | None = None,
        steps: int = Query(default=4, ge=1, le=96),
        driver=Depends(current_driver),
    ):
        at = timestamp(as_of) if as_of else assistant.now()
        result = assistant.city.forecast(at, steps)
        return {
            "as_of": str(at),
            "timezone": timezone,
            "interval_minutes": 15,
            "method": "neural",
            "fresh_city_history": result["fresh_city_history"],
            "warnings": result["warnings"],
            "forecasts": [
                {
                    "slot_start": str(slot),
                    "zones": [
                        {
                            "zone": zone,
                            "expected_orders": round(float(result["counts"][i, j]), 3),
                        }
                        for j, zone in enumerate(result["zones"])
                    ],
                }
                for i, slot in enumerate(result["slots"])
            ],
        }

    @app.post("/me/assistant/audio")
    def voice(request: AssistantQuery, driver=Depends(current_driver)):
        result = assistant.answer(driver, request)
        return speech_response(result["speech_text"])

    @app.post("/me/speech")
    def speak(request: SpeechRequest, driver=Depends(current_driver)):
        # Speak the displayed response exactly; do not rerun recommendations.
        from .trip_logs import stage
        with stage("speech_synthesis"):
            return speech_response(request.text)

    def speech_response(text):
        folder = tempfile.TemporaryDirectory(prefix="driver-audio-")
        try:
            audio = synthesize(text, Path(folder.name) / "answer.wav")
        except Exception:
            folder.cleanup()
            raise
        return FileResponse(
            audio,
            media_type="audio/wav",
            filename="answer.wav",
            background=BackgroundTask(folder.cleanup),
        )

    @app.get("/me/notifications")
    def notifications(after_id: int = 0, driver=Depends(current_driver)):
        return {
            "notifications": assistant.notifications(driver, assistant.now(), after_id)
        }

    @app.post("/me/notifications/{notification_id}/ack")
    def acknowledge(notification_id: int, driver=Depends(current_driver)):
        with store.connect() as db:
            count = db.execute(
                "UPDATE notifications SET acknowledged_ts=? WHERE id=? AND driver_id=?",
                (str(assistant.now()), notification_id, driver),
            ).rowcount
        if not count:
            raise HTTPException(404, "Notification not found")
        return {"status": "acknowledged"}

    @app.get("/me/notifications/stream")
    async def stream(
        request: Request, after_id: int = 0, driver=Depends(current_driver)
    ):
        async def events():
            cursor = after_id
            while not await request.is_disconnected():
                notifications = await asyncio.to_thread(
                    assistant.notifications, driver, assistant.now(), cursor
                )
                for item in notifications:
                    cursor = item["id"]
                    yield f"id: {cursor}\nevent: profitable_order\ndata: {json.dumps(item,ensure_ascii=False)}\n\n"
                if not notifications:
                    yield ": keep-alive\n\n"
                await asyncio.sleep(1)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    @app.post("/me/recommendations/{recommendation_id}/feedback")
    def feedback(
        recommendation_id: str, request: Feedback, driver=Depends(current_driver)
    ):
        store.feedback(driver, recommendation_id, request.decision, assistant.now())
        return {"status": "recorded"}

    @app.get("/me/reports/{date}")
    def report(date: str, driver=Depends(current_driver)):
        return assistant.daily_report(driver, date)

    return app
