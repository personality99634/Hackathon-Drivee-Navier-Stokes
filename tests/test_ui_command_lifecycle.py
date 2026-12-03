"""Semantic preload never blocks strict commands or invents model readiness."""

import threading
from types import SimpleNamespace

import numpy as np
from fastapi.testclient import TestClient

from driver_demand.backend.embedding import EmbeddingUnavailable
from driver_demand.backend.ui_command_api import UiCommandPlanner
from driver_demand.backend.ui_commands import UiCommandRouter
from test_replay_demo import replay
from test_voice_lifecycle import setup


class Encoder:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def encode(self, texts):
        self.calls += 1
        self.entered.set()
        assert self.release.wait(3), "Test must release fake model loading"
        return np.ones((len(texts), 4), dtype=np.float32) / 2


def test_background_preload_keeps_grammar_live_and_deduplicates_start():
    encoder = Encoder()
    planner = UiCommandPlanner(None, UiCommandRouter(encoder=encoder))
    planner.start(enabled=True)
    assert encoder.entered.wait(1)
    assert planner.status() == {"semantic_ready": False, "semantic_loading": True,
                                "warmup": "loading", "error": None}
    # The worker owns the semantic vector lock; strict grammar must not take it.
    assert planner._route("Прими первый заказ")["action"] == "accept_order"
    thread = planner._warmup_thread
    planner.start(enabled=True)
    assert planner._warmup_thread is thread
    encoder.release.set()
    thread.join(2)
    assert not thread.is_alive() and encoder.calls == 1
    assert planner.status()["semantic_ready"] and planner.status()["warmup"] == "ready"
    planner.start(enabled=True)
    planner._warmup_thread.join(2)
    assert encoder.calls == 1  # Cached anchor vectors share the same frozen encoder.
    planner.stop()
    assert not planner.status()["semantic_ready"]


def test_disabled_preload_never_constructs_default_router(monkeypatch):
    from driver_demand.backend import ui_commands

    def forbidden():
        raise AssertionError("Offline/test app must not load a semantic model")

    monkeypatch.setattr(ui_commands, "default_ui_router", forbidden)
    planner = UiCommandPlanner(None)
    planner.start(enabled=False)
    assert planner.router is None and planner._warmup_thread is None
    assert planner.status() == {"semantic_ready": False, "semantic_loading": False,
                                "warmup": "disabled", "error": None}


def test_missing_model_reports_false_and_preserves_strict_commands():
    def missing(texts):
        raise EmbeddingUnavailable("private model path and installation details")

    planner = UiCommandPlanner(None, UiCommandRouter(encoder=SimpleNamespace(encode=missing)))
    planner.start(enabled=True)
    planner._warmup_thread.join(2)
    assert planner.status() == {"semantic_ready": False, "semantic_loading": False,
                                "warmup": "error", "error": "semantic_model_unavailable"}
    assert planner._route("В каком мы районе")["action"] == "current_zone"
    planner.stop()


def test_shutdown_does_not_wait_for_loading_or_later_claim_ready():
    encoder = Encoder()
    planner = UiCommandPlanner(None, UiCommandRouter(encoder=encoder))
    planner.start(enabled=True)
    assert encoder.entered.wait(1)
    planner.stop()
    assert planner.status()["warmup"] == "closed"
    encoder.release.set()
    planner._warmup_thread.join(2)
    assert planner.status() == {"semantic_ready": False, "semantic_loading": False,
                                "warmup": "closed", "error": None}


def test_production_test_mode_disables_preload_and_exposes_safe_health(replay):
    planner = replay["app"].state.ui_commands
    assert planner.router is None and planner._warmup_thread is None
    assert replay["client"].get("/health").json()["ui_commands"] == {
        "semantic_ready": False, "semantic_loading": False, "warmup": "disabled", "error": None}


def test_shared_server_lifecycle_starts_semantics_without_blocking_voice_health(setup):
    app, voice = setup(worker_interval=0, voice_warmup=True)
    encoder = Encoder()
    planner = UiCommandPlanner(None, UiCommandRouter(encoder=encoder))
    app.state.ui_commands = planner
    try:
        with TestClient(app) as client:
            assert voice.started.wait(1) and encoder.entered.wait(1)
            app.state.voice_lifecycle.thread.join(1)
            health = client.get("/health").json()
            assert health["status"] == "ok" and health["voice"]["ready"]
            assert health["ui_commands"]["semantic_loading"]
            assert not health["ui_commands"]["semantic_ready"]
            assert planner._route("Заверши поездку")["action"] == "complete_trip"
        assert planner.status()["warmup"] == "closed"
    finally:
        encoder.release.set()
        planner._warmup_thread.join(2)
    assert not planner.status()["semantic_ready"]
