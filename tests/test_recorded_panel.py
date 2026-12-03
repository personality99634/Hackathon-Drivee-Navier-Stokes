"""The recorded tab must never control the city server or start a real process in tests."""

import json
import os
import time
from unittest.mock import Mock

import pytest

from driver_demand.recorded_panel import RecordedController, RecordedControlError, RecordedPanel


@pytest.fixture
def controller(tmp_path):
    tools = tmp_path / ".tools"
    tools.mkdir()
    (tools / "server-panel.json").write_text(json.dumps({"pairing_code": "002345"}), encoding="utf-8")
    return RecordedController(tmp_path)


def test_recorded_controller_uses_separate_port_and_credentials(controller):
    assert controller.base == "http://127.0.0.1:8002"
    assert controller.key_path.name == "recorded-admin.key"
    assert controller.config["pairing_code"] == "002345"
    assert not (controller.tools / "demo-admin.key").exists()
    with pytest.raises(RecordedControlError):
        RecordedController(controller.root, port=8000)


def test_phone_addresses_only_use_recorded_port(controller, monkeypatch):
    monkeypatch.setattr("driver_demand.recorded_panel.socket.getaddrinfo", lambda *a: [
        (None, None, None, None, ("192.168.1.5", 0)),
        (None, None, None, None, ("127.0.0.1", 0)),
        (None, None, None, None, ("192.168.1.5", 0))])
    assert controller.addresses() == ["http://192.168.1.5:8002"]


def test_recorded_saved_code_is_not_overwritten_by_city_code(controller):
    controller.config_path.write_text(json.dumps({"pairing_code": "654321"}), encoding="utf-8")
    reopened = RecordedController(controller.root)
    assert reopened.config["pairing_code"] == "654321"


def test_connection_uses_actual_recorded_server_settings(controller, monkeypatch):
    monkeypatch.setattr(controller, "port_open", lambda: True)
    server = {"project": str(controller.root), "folder": str(controller.root/'another-shift'),
              "pairing_code": "active-code"}
    monkeypatch.setattr(controller, "_request", lambda path, *a, **k:
        {"mode": "recorded_shift"} if path == "/health" else {"ready": True, "server": server, "recording": {"shift_id": "active-shift"}})
    state = controller.state()
    assert state["server"] == server
    assert controller.config["pairing_code"] == "active-code"
    assert controller.config["folder"] == server["folder"]
    assert controller.config["shift_id"] == "active-shift"


def test_recorded_server_of_another_checkout_is_not_controlled(controller, monkeypatch):
    monkeypatch.setattr(controller, "port_open", lambda: True)
    request = Mock(side_effect=lambda path, *a, **k: {"mode": "recorded_shift"} if path == "/health"
                   else {"server": {"project": str(controller.root/'different-project')}})
    monkeypatch.setattr(controller, "_request", request)
    for action in (controller.state, controller.start, controller.stop):
        with pytest.raises(RecordedControlError, match="другого проекта"):
            action()
    assert all(call.args[0] in {"/health", "/recorded/admin/state"} for call in request.call_args_list)


def test_wrong_service_is_never_started_or_stopped(controller, monkeypatch):
    monkeypatch.setattr(controller, "port_open", lambda: True)
    request = Mock(return_value={"mode": "city"})
    monkeypatch.setattr(controller, "_request", request)
    for action in (controller.state, controller.start, controller.stop):
        with pytest.raises(RecordedControlError, match="другим сервисом"):
            action()
    assert all(call.args == ("/health",) for call in request.call_args_list)
    with pytest.raises(RecordedControlError, match="занят"):
        controller.prepare("missing")


def test_start_and_stop_only_use_authenticated_recorded_endpoints(controller, monkeypatch):
    monkeypatch.setattr(controller, "port_open", lambda: True)
    requests = []
    def request(path, body=None, timeout=3):
        requests.append((path, body))
        return {"mode": "recorded_shift"} if path == "/health" else {"ready": True}
    monkeypatch.setattr(controller, "_request", request)
    assert controller.start()["ready"]
    assert controller.stop()["process_state"] == "stopping"
    assert ("/recorded/admin/start", {}) in requests
    assert ("/recorded/admin/shutdown", {}) in requests
    assert not any(path.startswith("/demo/") for path, _ in requests)


def test_owned_early_socket_reservation_is_loading_and_can_be_stopped(controller, monkeypatch):
    process = Mock()
    process.poll.return_value = None
    controller.process = process
    controller.launched_at = time.monotonic()
    monkeypatch.setattr(controller, "port_open", lambda: True)
    monkeypatch.setattr(controller, "_request", Mock(side_effect=RecordedControlError("Сервер записанной смены не отвечает: timeout")))
    assert controller.state()["process_state"] == "starting"
    def stopped(**kwargs):
        process.poll.return_value = 0
        monkeypatch.setattr(controller, "port_open", lambda: False)
    process.wait.side_effect = stopped
    assert controller.stop()["process_state"] == "stopped"
    process.terminate.assert_called_once()


def test_prepare_uses_project_python_separate_logs_and_explicit_shift(controller, monkeypatch):
    source = controller.root / "final_shift"
    source.mkdir()
    for name in ("feed_snapshots", "smart_notifications", "orders", "zone_distances"):
        (source / (name + ".csv")).write_text("header\n", encoding="utf-8")
    python = controller.root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    python.touch()
    process = Mock()
    process.poll.return_value = None
    popen = Mock(return_value=process)
    monkeypatch.setattr("driver_demand.recorded_panel.subprocess.Popen", popen)
    monkeypatch.setattr(controller, "port_open", lambda: False)
    assert controller.prepare(str(source), "007")["process_state"] == "starting"
    args = popen.call_args.args[0]
    assert args[:3] == [str(python), "-m", "driver_demand.recorded_server"]
    assert args[args.index("--shift-id") + 1] == "007"
    assert args[args.index("--port") + 1] == "8002"
    assert args[args.index("--pairing-code") + 1] == "002345"
    assert popen.call_args.kwargs["stdin"] is not None
    assert (controller.tools / "recorded-server.out.log").exists()
    assert not (controller.tools / "demo-server.out.log").exists()
    with pytest.raises(RecordedControlError, match="уже"):
        controller.prepare(str(source), "007")
    assert popen.call_count == 1
    controller.stop()
    process.terminate.assert_called_once()
    process.wait.assert_called_once_with(timeout=10)


def test_failed_preflight_creates_no_process_or_saved_source(controller, monkeypatch):
    popen = Mock()
    monkeypatch.setattr("driver_demand.recorded_panel.subprocess.Popen", popen)
    monkeypatch.setattr(controller, "port_open", lambda: False)
    with pytest.raises(RecordedControlError, match="feed_snapshots.csv"):
        controller.prepare(str(controller.root))
    popen.assert_not_called()
    assert not controller.config_path.exists()


def test_panel_renders_only_current_snapshot_and_has_no_clock_controls(controller, monkeypatch):
    import tkinter as tk
    from tkinter import ttk
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(str(exc))
    root.withdraw()
    try:
        frame = RecordedPanel(root, controller.root)
        state = {"process_state": "running", "ready": True, "recording": {"shift_id": "007", "driver_id": "1"},
            "simulation": {"status": "running", "elapsed_seconds": 4, "duration_seconds": 7200,
                "start_at": "2025-12-10 12:00:00.000", "end_at": "2025-12-10 14:00:00.000",
                "simulated_at": "2025-12-10 12:00:04.000",
                "driver_zone": "5", "feed": {"ts": "2025-12-10 12:00:00.000", "orders": [{"order_id": "001", "from_zone": "5", "to_zone": "6", "passenger_price": 250, "pickup_m": 100}]},
                "notifications": [{"order_id": "003", "order": {"from_zone": "6", "to_zone": "7"}, "price": 300, "pickup_m": 200, "remaining_seconds": 30}]},
            "clients": [{"driver_id": "1"}], "model": {"max_train_ts": "2025-12-09"}, "voice": {"ready": True}, "tts": {"ready": True}}
        frame.current = state
        frame._render(state)
        assert len(frame.table.get_children()) == 2
        assert frame.status_label.cget("text") == "Воспроизведение идёт"
        assert frame.start_button.instate(["disabled"])
        assert not frame.stop_button.instate(["disabled"])
        assert frame.folder_entry.instate(["disabled"])
        assert "2025-12-09" in frame.readiness.cget("text")
        assert "4 / 7200 с" in frame.metrics.cget("text")
        assert "2025-12-10 14:00:00.000" in frame.metrics.cget("text")
        assert frame.start_button.cget("text") == "Начать прогон"
        state["simulation"]["status"] = "finished"
        frame._render(state)
        assert frame.start_button.instate(["disabled"])
        assert "выключите" in frame.status_label.cget("text")
        def all_widgets(widget):
            for child in widget.winfo_children():
                yield child
                yield from all_widgets(child)
        buttons = [str(widget.cget("text")).lower() for widget in all_widgets(frame) if isinstance(widget, ttk.Button)]
        assert not any(word in text for text in buttons for word in ("пауза", "перемот", "скип", "скорость"))
        frame.controller.stop = Mock()
        frame.close()
        frame.controller.stop.assert_not_called()
    finally:
        root.destroy()
