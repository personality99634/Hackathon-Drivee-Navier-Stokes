"""Server voice lifecycle without downloaded weights or a running city simulation."""

import asyncio
import json
import threading

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from driver_demand.backend import api, voice_recognition
from driver_demand.backend.schemas import DriverProfile


class FakeRecognizer:
    def __init__(self):
        self.closes = 0

    def AcceptWaveform(self, audio):
        return False

    def PartialResult(self):
        return json.dumps({"partial": ""})

    def close(self):
        self.closes += 1


class FakeFactory:
    engine = "fake-quality"

    def __init__(self):
        self.started, self.release = threading.Event(), threading.Event()
        self.release.set()
        self.loaded = False
        self.failure = None
        self.warmups = self.closes = 0
        self.thread = None
        self.recognizers = []

    def warmup(self):
        self.thread = threading.get_ident()
        self.warmups += 1
        self.started.set()
        assert self.release.wait(2), "Fake model load was not released"
        if self.failure:
            raise self.failure
        self.loaded = True

    def status(self):
        return {"engine": self.engine, "ready": self.loaded and not self.closes, "error": None}

    def __call__(self):
        recognizer = FakeRecognizer()
        self.recognizers.append(recognizer)
        return recognizer

    def close(self):
        self.closes += 1


class FakeAssistant:
    def __init__(self, *args, **kwargs):
        self.notifications_started = threading.Event()

    def process_notifications(self):
        self.notifications_started.set()


@pytest.fixture
def setup(monkeypatch, tmp_path):
    factory = FakeFactory()
    monkeypatch.setattr(voice_recognition, "create_recognizer_factory", lambda *args: factory)
    monkeypatch.setattr(api, "DriverAssistant", FakeAssistant)
    apps = []

    def create(**options):
        app = api.create_backend(
            tmp_path / (str(len(apps)) + ".sqlite3"), tmp_path / "unused-models",
            "test-service-key-longer-than-24-characters", **options,
        )
        apps.append(app)
        return app, factory

    yield create
    factory.release.set()
    for app in apps:
        thread = app.state.voice_lifecycle.thread
        if thread is not None:
            thread.join(timeout=1)
            assert not thread.is_alive()


def test_offline_mode_does_not_preload_and_shutdown_releases_sessions(setup):
    app, factory = setup(worker_interval=0)
    token = app.state.store.create_driver("23357", DriverProfile())
    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["status"] == "ok"
        assert health["voice"] == {
            "engine": "fake-quality", "ready": False, "error": None, "warmup": "disabled",
        }
        assert factory.warmups == 0
        assert client.post("/me/voice/sessions", json={}, headers={"Authorization": "Bearer " + token}).status_code == 200
        assert factory.recognizers[0].closes == 0
    assert app.state.voice_sessions.closed
    assert factory.closes == 1 and factory.recognizers[0].closes == 1
    assert app.state.voice_lifecycle.status()["warmup"] == "closed"
    assert not app.state.voice_lifecycle.status()["ready"]


def test_background_warmup_does_not_block_loop_or_notifications(setup):
    app, factory = setup(worker_interval=0.01)
    factory.release.clear()

    @app.get("/test-loop")
    async def loop_probe():
        return {"thread": threading.get_ident()}

    with TestClient(app) as client:
        assert factory.started.wait(1)
        assert app.state.assistant.notifications_started.wait(1)
        response = client.get("/test-loop")
        assert response.status_code == 200 and response.json()["thread"] != factory.thread
        assert client.get("/health").json()["voice"]["warmup"] == "loading"
        assert not factory.loaded
        factory.release.set()
        app.state.voice_lifecycle.thread.join(timeout=1)
        assert client.get("/health").json()["voice"] == {
            "engine": "fake-quality", "ready": True, "error": None, "warmup": "ready",
        }
    assert factory.closes == 1


def test_explicit_opt_in_works_with_notification_worker_disabled(setup):
    app, factory = setup(worker_interval=0, voice_warmup=True)
    with TestClient(app) as client:
        assert factory.started.wait(1)
        app.state.voice_lifecycle.thread.join(timeout=1)
        assert factory.warmups == 1
        assert client.get("/health").json()["voice"]["ready"]
        assert not app.state.assistant.notifications_started.is_set()


def test_missing_models_do_not_fail_server_start_or_hide_health(setup, caplog):
    app, factory = setup(worker_interval=0.01)
    factory.failure = HTTPException(503, "Install voice models with scripts/setup_voice.py")
    with TestClient(app) as client:
        assert factory.started.wait(1)
        app.state.voice_lifecycle.thread.join(timeout=1)
        health = client.get("/health")
        assert health.status_code == 200 and health.json()["status"] == "ok"
        voice = health.json()["voice"]
        assert voice["warmup"] == "error" and not voice["ready"]
        assert "setup_voice.py" in voice["error"]
        assert app.state.assistant.notifications_started.wait(1)
    assert factory.closes == 1
    assert "Voice model warmup unavailable" in caplog.text


def test_shutdown_does_not_wait_for_native_warmup_or_reopen_closed_status(setup):
    app, factory = setup(worker_interval=0, voice_warmup=True)
    factory.release.clear()
    with TestClient(app):
        assert factory.started.wait(1)
    # The model is still loading, but the server has already released its voice sessions.
    assert not factory.loaded and factory.closes == 1
    assert app.state.voice_lifecycle.thread.is_alive()
    factory.release.set()
    app.state.voice_lifecycle.thread.join(timeout=1)
    assert app.state.voice_lifecycle.status()["warmup"] == "closed"
    assert not app.state.voice_lifecycle.status()["ready"]


def test_successful_later_load_clears_previous_health_error(setup):
    app, factory = setup(worker_interval=0, voice_warmup=True)
    factory.failure = HTTPException(503, "Models not installed yet")
    with TestClient(app) as client:
        assert factory.started.wait(1)
        app.state.voice_lifecycle.thread.join(timeout=1)
        assert client.get("/health").json()["voice"]["error"]
        factory.failure = None
        factory.warmup()  # A later voice-session request can retry after setup has completed.
        assert client.get("/health").json()["voice"] == {
            "engine": "fake-quality", "ready": True, "error": None, "warmup": "ready",
        }


def test_lifespan_finally_releases_voice_on_exception(setup):
    app, factory = setup(worker_interval=0)

    async def run():
        with pytest.raises(RuntimeError, match="test lifecycle failure"):
            async with app.router.lifespan_context(app):
                raise RuntimeError("test lifecycle failure")

    asyncio.run(run())
    assert factory.closes == 1 and app.state.voice_sessions.closed


def test_legacy_factory_without_warmup_remains_lazy(setup, monkeypatch):
    app, factory = setup(worker_interval=0.01)
    monkeypatch.setattr(factory, "warmup", None)
    with TestClient(app) as client:
        assert client.get("/health").json()["voice"]["warmup"] == "lazy"
        assert factory.warmups == 0
        assert app.state.assistant.notifications_started.wait(1)
    assert factory.closes == 1
