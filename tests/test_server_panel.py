"""Operator controls do not create a driver or alter the source archive."""

import json
from pathlib import Path
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from driver_demand.backend.demo_admin import install_admin
from driver_demand.server_control import ControlError, ServerController
from test_replay_demo import replay, DAY


KEY = "local-operator-key-" + "a" * 40


def test_new_workspace_generates_pairing_code_and_saved_code_is_preserved(
    tmp_path, monkeypatch
):
    generate = Mock(return_value=42)
    monkeypatch.setattr("driver_demand.server_control.secrets.randbelow", generate)
    controller = ServerController(tmp_path)
    assert controller.config["pairing_code"] == "000042"
    generate.assert_called_once_with(1_000_000)
    controller.config_path.write_text(
        json.dumps({"port": 8000, "pairing_code": "654321"}), encoding="utf-8"
    )
    reopened = ServerController(tmp_path)
    assert reopened.config["pairing_code"] == "654321"
    generate.assert_called_once_with(1_000_000)


def admin(replay):
    app = replay["app"]
    install_admin(
        app, app.state.demo, KEY, "123456", Path(replay["source"]).parent / "models"
    )
    return replay["client"], {"X-Demo-Admin-Key": KEY}


def test_admin_access_requires_local_host_and_separate_key(replay):
    client, headers = admin(replay)
    assert client.get("/demo/admin/snapshot").status_code == 401
    assert client.post("/demo/admin/shutdown", json={}).status_code == 401
    assert (
        client.get(
            "/demo/admin/snapshot", headers={"X-Demo-Admin-Key": "123456"}
        ).status_code
        == 401
    )
    with TestClient(replay["app"], client=("192.168.0.55", 1234)) as remote:
        assert remote.get("/demo/admin/snapshot", headers=headers).status_code == 403
    assert client.get("/demo/admin/snapshot", headers=headers).status_code == 200


def test_overview_does_not_create_clients_and_records_only_real_client_activity(replay):
    client, headers = admin(replay)
    app = replay["app"]
    app.state.demo_client_seen.clear()
    before = app.state.demo.engine.snapshot()
    data = client.get("/demo/admin/snapshot", headers=headers).json()
    assert data["simulation"]["run_id"] == before["run_id"]
    assert data["simulation"]["simulated_at"] == before["at"]
    assert len(data["clients"]) == 1 and data["clients_recently_seen"] == 0
    assert data["clients"][0]["last_seen"] is None
    assert data["coverage"]["excluded_cancelled"] == 1
    assert all(order["archive_status"] != "cancelled" for order in data["orders"])
    assert (
        sum(zone["open_orders"] for zone in data["zones"])
        == data["simulation"]["stats"]["current_open_orders"]
    )
    client.get("/demo/session").raise_for_status()
    data = client.get("/demo/admin/snapshot", headers=headers).json()
    assert data["clients_recently_seen"] == 1
    assert len(data["clients"]) == 1
    assert "access_token" not in str(data) and "token_hash" not in str(data)


def test_operator_can_control_clock_and_inspect_real_claims(replay):
    client, headers = admin(replay)
    accepted = client.post("/demo/orders/100/accept", json={"price": 345})
    assert accepted.status_code == 200
    data = client.get("/demo/admin/snapshot", headers=headers).json()
    assert data["claims"][0]["offered_price"] == 345
    assert data["clients"][0]["active_order_id"] == "100"
    details = client.get("/demo/admin/drivers/23357", headers=headers)
    assert details.status_code == 200, details.text
    assert details.json()["orders"]["orders"][0]["offered_price"] == 345
    assert (
        client.get("/demo/admin/drivers/no-such-driver", headers=headers).status_code
        == 404
    )
    changed = client.post(
        "/demo/admin/simulation",
        headers=headers,
        json={"advance_seconds": 60, "speed": 10},
    )
    assert changed.status_code == 200 and changed.json()["speed"] == 10
    assert changed.json()["simulated_at"] == DAY + "12:01:30"
    assert (
        client.post(
            "/demo/admin/simulation", headers=headers, json={"at": "1900-01-01"}
        ).status_code
        == 422
    )


def test_chart_uses_selected_day_and_playback_stops_before_next_day(replay):
    client, headers = admin(replay)

    def chart():
        response = client.get("/demo/admin/snapshot", headers=headers)
        response.raise_for_status()
        return response.json()["throughput"]

    full_day = chart()
    assert full_day["start_at"] == "2025-12-10 00:00:00"
    assert full_day["end_at"] == "2025-12-11 00:00:00"
    assert full_day["period_kind"] == "selected_day"
    assert full_day["source"] == "csv_archive"
    assert full_day["totals"] == {"started": 3, "completed": 3}
    client.post(
        "/demo/admin/simulation", headers=headers,
        json={"at": "2025-12-10 23:59:00", "running": False},
    ).raise_for_status()
    stopped = client.post(
        "/demo/admin/simulation", headers=headers, json={"advance_seconds": 120},
    )
    stopped.raise_for_status()
    state = stopped.json()
    assert state["simulated_at"].startswith("2025-12-10 23:59:59")
    assert state["period_start"] == "2025-12-10 00:00:00"
    assert state["start_at"] == "2025-12-10 23:59:00"
    assert state["period_finished"] is True and state["running"] is False
    assert chart() == full_day
    client.post(
        "/demo/admin/simulation", headers=headers,
        json={"at": "2025-12-11 12:00:00", "running": False},
    ).raise_for_status()
    next_day = chart()
    assert next_day["start_at"] == "2025-12-11 00:00:00"
    assert next_day["totals"] == {"started": 0, "completed": 0}
    client.post(
        "/demo/admin/simulation", headers=headers,
        json={"at": "2025-12-10 12:00:00", "running": False},
    ).raise_for_status()
    assert chart() == full_day


def test_shutdown_flushes_and_pauses_but_preserves_run(replay):
    client, headers = admin(replay)
    app = replay["app"]
    stopped = []
    app.state.request_shutdown = lambda: stopped.append(True)
    run = app.state.demo.run_id
    client.post("/demo/admin/simulation", headers=headers, json={"running": True})
    response = client.post("/demo/admin/shutdown", headers=headers, json={})
    assert response.status_code == 200
    assert stopped == [True]
    assert app.state.demo.running is False and app.state.demo.run_id == run


def test_controller_never_launches_over_occupied_port(tmp_path, monkeypatch):
    controller = ServerController(tmp_path)
    monkeypatch.setattr(controller, "port_open", lambda: True)
    launch = Mock()
    monkeypatch.setattr("driver_demand.server_control.subprocess.Popen", launch)
    with pytest.raises(ControlError, match="занят"):
        controller.start()
    launch.assert_not_called()


def test_controller_launch_is_hidden_and_shutdown_targets_authenticated_instance(
    tmp_path, monkeypatch
):
    python = tmp_path / ".venv/Scripts/python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    controller = ServerController(tmp_path, port=8123)
    monkeypatch.setattr(controller, "port_open", lambda: False)
    process = Mock(pid=4321)
    process.poll.return_value = None
    launch = Mock(return_value=process)
    monkeypatch.setattr("driver_demand.server_control.subprocess.Popen", launch)
    controller.start()
    args, kwargs = launch.call_args
    assert args[0][:3] == [str(python), "-m", "driver_demand.demo_server"]
    assert "--simulated-at" not in args[0]  # Resume the saved run.
    assert args[0][args[0].index("--port") + 1] == "8123"
    assert args[0][args[0].index("--apk") + 1] == str(
        tmp_path / "downloads/driver-ai-demo.apk"
    )
    assert kwargs["cwd"] == tmp_path and "creationflags" in kwargs
    assert len(controller.key) >= 32
    assert "key" not in controller.config
    controller.api = Mock(return_value={"stopping": True})
    controller.stop()
    controller.api.assert_called_once_with("shutdown", {}, timeout=30)
    process.terminate.assert_not_called()


def test_reopened_panel_recognizes_existing_startup_and_does_not_spawn_again(
    tmp_path, monkeypatch
):
    controller = ServerController(tmp_path)
    monkeypatch.setattr(controller, "port_open", lambda: False)
    monkeypatch.setattr(controller, "_external_starting", lambda: True)
    launch = Mock()
    monkeypatch.setattr("driver_demand.server_control.subprocess.Popen", launch)
    assert controller.status()["state"] == "starting"
    with pytest.raises(ControlError, match="уже выполняется"):
        controller.start()
    launch.assert_not_called()
