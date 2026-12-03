"""One visible scenario, one recorded controller, no live server or database."""

from concurrent.futures import Future
import tkinter as tk
from unittest.mock import Mock

import pytest

from driver_demand import recorded_panel, server_panel


class ImmediateExecutor:
    def __init__(self, **kwargs):
        pass

    def submit(self, job):
        future = Future()
        try:
            future.set_result(job())
        except Exception as exc:
            future.set_exception(exc)
        return future

    def shutdown(self, **kwargs):
        pass


@pytest.fixture(scope="module")
def tk_root():
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(str(exc))
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def panel(tk_root, tmp_path, monkeypatch):
    # One interpreter per test module avoids repeatedly reloading the system
    # Tcl/Tk libraries. Each panel still owns an independent hidden window.
    root = tk.Toplevel(tk_root)
    root.withdraw()
    city = Mock(root=tmp_path, port=8000, base="http://127.0.0.1:8000",
                database=tmp_path / "city.sqlite3", config={"pairing_code": "city-code"})
    city.status.return_value = {"state": "stopped", "message": "City is off"}
    city.logs.return_value = "city logs"
    city.addresses.return_value = ["http://192.168.0.5:8000"]
    recorded = Mock(root=tmp_path, port=8002, base="http://127.0.0.1:8002",
                    config={"pairing_code": "recorded-code", "folder": str(tmp_path / "final_shift")})
    recorded.state.return_value = {"process_state": "stopped", "ready": False, "message": "Recorded is off"}
    recorded.prepare.return_value = {"process_state": "starting", "ready": False}
    recorded.stop.return_value = {"process_state": "stopped", "ready": False}
    recorded.logs.return_value = "recorded logs"
    recorded.addresses.return_value = ["http://192.168.0.5:8002"]
    monkeypatch.setattr(recorded_panel, "RecordedController", Mock(return_value=recorded))
    monkeypatch.setattr(recorded_panel, "ThreadPoolExecutor", ImmediateExecutor)
    monkeypatch.setattr(server_panel, "ThreadPoolExecutor", ImmediateExecutor)
    value = server_panel.ServerPanel(root, city)
    # Manually drain jobs in these tests; never run permanent poll chains.
    value.recorded_panel.after_cancel(value.recorded_panel._timer)
    value.recorded_panel.after_cancel(value.recorded_panel._poll_timer)
    for timer in root.tk.call("after", "info"):
        root.after_cancel(timer)
    yield value, city, recorded
    value.close()


def stopped(panel):
    panel.recorded_panel.current = {"process_state": "stopped", "ready": False}
    panel._recorded_changed(panel.recorded_panel.current, False)


def ready(panel):
    state = {"process_state": "running", "ready": True,
             "server": {"pairing_code": "actual-code", "folder": "X:/actual-csv", "apk_present": True},
             "recording": {"driver_id": "007", "shift_id": "shift-01"},
             "simulation": {"status": "idle", "duration_seconds": 7200}}
    panel.recorded_panel.current = state
    panel._recorded_changed(state, False)
    return state


def switch(panel, name):
    panel.scenario_choice.set(server_panel.SCENARIOS[name])
    panel._scenario_changed()


def test_default_recorded_tabs_and_connection_do_not_show_city_data(panel):
    app, city, recorded = panel
    assert app.scenario == "recorded"
    assert app.scenario_choice.get() == "Запись CSV"
    assert app.tabs.select() == str(app.recorded_panel)
    for name, page in app.pages.items():
        assert app.tabs.tab(page, "state") == ("normal" if name in {"Подключение", "Журнал"} else "hidden")
    assert "8002" in app.power_hint.cget("text")
    assert "recorded-code" in app.connection_text and "8000" not in app.connection_text
    assert app.play.instate(["disabled"]) and app.advance_minute.instate(["disabled"])
    city.status.assert_not_called()
    city.addresses.assert_not_called()


def test_primary_toggle_prepares_selected_csv_without_starting_clock_then_stops_loading(panel):
    app, city, recorded = panel
    stopped(app)
    app.recorded_panel.folder.set("X:/selected-shift")
    app.recorded_panel.shift.set("0007")
    app.toggle_server()
    recorded.prepare.assert_called_once_with("X:/selected-shift", "0007")
    assert app.recorded_panel.busy
    app.toggle_server()  # Busy operation cannot be duplicated by the main switch.
    assert recorded.prepare.call_count == 1
    app.recorded_panel._drain()
    assert app.server_state == "starting"
    assert app.power.cget("cursor") == "hand2"
    app.toggle_server()
    app.recorded_panel._drain()
    recorded.stop.assert_called_once()
    recorded.start.assert_not_called()
    city.start.assert_not_called()
    city.stop.assert_not_called()


def test_recorded_refresh_uses_child_queue_and_never_opens_city_database(panel, monkeypatch):
    app, city, recorded = panel
    archive = Mock(side_effect=AssertionError("City archive must stay unopened"))
    monkeypatch.setattr(server_panel, "archive_for_demo", archive)
    monkeypatch.setattr(server_panel, "load_layout", archive)
    app.refresh()
    app.refresh()  # Same child operation in flight.
    recorded.state.assert_called_once()
    app.recorded_panel._drain()
    assert app._refresh_data() == (app.recorded_state, "recorded logs")
    assert app.logs.get("1.0", "end-1c") == "recorded logs"
    city.status.assert_not_called()
    archive.assert_not_called()


def test_recorded_connection_uses_actual_code_driver_apk_and_copy(panel, monkeypatch):
    app, city, recorded = panel
    ready(app)
    assert "actual-code" in app.connection_text and "recorded-code" not in app.connection_text
    assert "Водитель из выбранной записи: 007" in app.connection_text
    assert "X:/actual-csv" in app.connection_text
    assert "city.sqlite3" not in app.connection_text
    opened = Mock()
    monkeypatch.setattr(server_panel.webbrowser, "open", opened)
    app.open_apk()
    opened.assert_called_once_with(recorded.base)
    app.copy_connection()
    assert app.root.clipboard_get() == app.connection_text
    assert "actual-code" in app.root.clipboard_get()
    city.addresses.assert_not_called()


def test_switching_scenarios_preserves_servers_and_separate_snapshots(panel, monkeypatch):
    app, city, recorded = panel
    recorded_state = ready(app)
    monkeypatch.setattr(app, "refresh", Mock())
    app.city_state = city.status.return_value
    switch(app, "city")
    assert app.scenario == "city" and "8000" in app.power_hint.cget("text")
    assert app.tabs.tab(app.recorded_panel, "state") == "hidden"
    assert app.tabs.tab(app.pages["Карта"], "state") == "normal"
    assert "city-code" in app.connection_text and "actual-code" not in app.connection_text
    assert app.recorded_state == recorded_state
    opened = Mock()
    monkeypatch.setattr(server_panel.webbrowser, "open", opened)
    app.open_apk()
    opened.assert_called_once_with(city.base)
    app.toggle_server()
    app._drain()
    city.start.assert_called_once()
    switch(app, "recorded")
    assert app.server_state == "running"
    assert "actual-code" in app.connection_text
    recorded.stop.assert_not_called()
    city.stop.assert_not_called()
    recorded.start.assert_not_called()


def test_switch_is_blocked_during_child_job_and_foreign_error_cannot_stop_server(panel):
    app, city, recorded = panel
    app.recorded_panel.busy = True
    switch(app, "city")
    assert app.scenario == "recorded" and app.scenario_choice.get() == "Запись CSV"
    app.recorded_panel.busy = False
    app.recorded_panel.current = {"process_state": "unavailable", "ready": False}
    app._recorded_changed(app.recorded_panel.current, False, "Порт занят другим сервисом")
    app.toggle_server()
    assert "другим сервисом" in app.notice.cget("text")
    assert app.power.cget("cursor") == "watch"
    recorded.stop.assert_not_called()
    recorded.prepare.assert_not_called()
    city.stop.assert_not_called()


def test_late_city_result_does_not_replace_recorded_header_or_connection(panel):
    app, city, recorded = panel
    ready(app)
    before = app.connection_text
    city_snapshot = {"simulation": {"run_id": "city-run"}, "server": {"pid": 999}}
    app._receive(({"state": "running", "snapshot": city_snapshot}, "late city logs"))
    assert app.snapshot == city_snapshot
    assert app.server_state == "running" and app.connection_text == before
    assert app.recorded_state["recording"]["driver_id"] == "007"
    assert app.logs.get("1.0", "end-1c") == "recorded logs"
    app.control({"advance_seconds": 300})
    city.api.assert_not_called()


def test_export_saves_only_active_recorded_snapshot(panel, tmp_path, monkeypatch):
    import json
    app, city, recorded = panel
    state = ready(app)
    app.snapshot = {"private_city": "not the selected scenario"}
    target = tmp_path / "export.json"
    monkeypatch.setattr(server_panel.filedialog, "asksaveasfilename", lambda **kwargs: str(target))
    app.export()
    assert json.loads(target.read_text(encoding="utf-8")) == state
