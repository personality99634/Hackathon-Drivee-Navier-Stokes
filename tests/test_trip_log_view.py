"""Trip diagnostics stay scoped, asynchronous and explicit about separate clocks."""

from copy import deepcopy
from threading import Event
import time
import tkinter as tk
from tkinter import ttk
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from driver_demand.trip_log_view import TripLogWindow, log_path, milliseconds, stage_label, trace_rows


IDENTITY = {"order_id": "100", "driver_id": "23357", "run_id": "run-one"}


def payload():
    events = [
        dict(IDENTITY, event_id="one", trace_id="req-1", source="client", operation="accept",
             stage="http_response_received", recorded_at="2026-12-03T08:00:02Z", elapsed_ms=1200,
             duration_ms=1100, status_code=200, detail="Ответ получен"),
        dict(IDENTITY, event_id="two", trace_id="req-1", source="server", operation="accept",
             stage="http_response_ready", recorded_at="2026-12-03T08:00:03Z", elapsed_ms=40,
             duration_ms=40, status_code=200, detail="Обработка сервера"),
        dict(IDENTITY, event_id="three", trace_id="req-2", source="client", operation="refresh",
             stage="ui_rendered", recorded_at="2026-12-03T08:00:04Z", elapsed_ms=10,
             duration_ms=None, status_code=None, detail="Экран поездки показан"),
    ]
    return {"trip": dict(IDENTITY, status="accepted", from_zone="1", to_zone="2", accepted_price=345),
            "events": events, "summary": {"event_count": 3, "client_events": 2, "server_events": 1,
                "trace_count": 2, "max_elapsed_ms": 1200, "max_duration_ms": 1100}, "truncated": False}


def test_log_request_freezes_trip_run_and_driver_with_safe_escaping():
    path, identity = log_path({"order_id": "10/2", "assigned_driver_id": "a&b", "run_id": "previous run"}, "current-run")
    assert urlsplit(path).path == "trips/10%2F2/logs"
    assert parse_qs(urlsplit(path).query) == {"run_id": ["previous run"], "driver_id": ["a&b"]}
    assert identity["run_id"] == "previous run"
    assert log_path({"order_id": "10", "driver_id": "archive-driver"}, "snapshot-run")[1]["run_id"] == "snapshot-run"
    with pytest.raises(ValueError, match="прогона"):
        log_path({"order_id": "10", "driver_id": "archive-driver"})


def test_trace_measurements_do_not_infer_latency_from_unrelated_clocks():
    rows = trace_rows(payload()["events"])
    assert [row["trace_id"] for row in rows] == ["req-1", "req-2"]
    assert rows[0]["client_duration"] == "1 100 мс"
    assert rows[0]["server_duration"] == "40 мс"
    assert rows[0]["http_duration"] == "1 100 мс"
    assert rows[0]["queue_duration"] == rows[0]["screen_duration"] == "—"
    assert rows[1]["client_duration"] == "—"  # elapsed is not substituted for duration
    assert (rows[0]["client"], rows[0]["server"]) == (1, 1)
    assert milliseconds(0) == "0 мс"
    for missing in (None, float("nan"), float("inf"), -1, "12", True):
        assert milliseconds(missing) == "—"


def test_queue_and_screen_latency_use_client_elapsed_despite_delayed_batch_receipt():
    events = [
        {"trace_id": "a", "source": "client", "stage": "trip_screen_ready", "elapsed_ms": 2300,
         "recorded_at": "2026-12-03T11:00:00Z"},
        {"trace_id": "a", "source": "server", "stage": "request_started", "elapsed_ms": 0,
         "recorded_at": "2026-12-03T10:01:00Z"},
        {"trace_id": "a", "source": "server", "stage": "worker_started", "elapsed_ms": 3,
         "recorded_at": "2026-12-03T10:01:00Z"},
        {"trace_id": "a", "source": "client", "stage": "worker_started", "elapsed_ms": 900,
         "recorded_at": "2026-12-03T11:02:00Z"},
        {"trace_id": "a", "source": "client", "stage": "request_started", "elapsed_ms": 100,
         "recorded_at": "2026-12-03T12:00:00Z"},
        {"trace_id": "a", "source": "client", "stage": "worker_queued", "elapsed_ms": 200,
         "recorded_at": "2026-12-03T12:00:00Z"},
        {"trace_id": "a", "source": "client", "stage": "worker_started", "elapsed_ms": 400,
         "recorded_at": "2026-12-03T12:00:00Z"},
        {"trace_id": "b", "source": "client", "stage": "request_started", "elapsed_ms": 0},
        {"trace_id": "b", "source": "client", "stage": "response_shown", "elapsed_ms": 80},
        {"trace_id": "incomplete", "source": "client", "stage": "worker_started", "elapsed_ms": 5},
        {"trace_id": "incomplete", "source": "client", "stage": "response_shown", "elapsed_ms": 30},
        {"trace_id": "invalid", "source": "client", "stage": "request_started", "elapsed_ms": 100},
        {"trace_id": "invalid", "source": "client", "stage": "worker_queued", "elapsed_ms": 100},
        {"trace_id": "invalid", "source": "client", "stage": "worker_started", "elapsed_ms": 90},
        {"trace_id": "no_queue_marker", "source": "client", "stage": "request_started", "elapsed_ms": 0},
        {"trace_id": "no_queue_marker", "source": "client", "stage": "worker_started", "elapsed_ms": 500},
    ]
    rows = {row["trace_id"]: row for row in trace_rows(events)}
    assert rows["a"]["queue_duration"] == "200 мс"  # UI preparation from elapsed 100 to 200 is excluded
    assert rows["a"]["screen_duration"] == "2 200 мс"
    assert rows["b"]["queue_duration"] == "—"
    assert rows["b"]["screen_duration"] == "80 мс"
    assert rows["incomplete"]["queue_duration"] == rows["incomplete"]["screen_duration"] == "—"
    assert rows["invalid"]["queue_duration"] == "—"
    assert rows["no_queue_marker"]["queue_duration"] == "—"
    assert rows["a"]["http_duration"] == "—"
    assert stage_label("request_started", "client") == "Нажатие / начало запроса"
    assert stage_label("worker_queued", "client") == "Задание поставлено в очередь Android"
    assert stage_label("claim_commit_finished", "server") == "Завершено: сохранение принятого заказа"
    assert stage_label("future_phase_started", "server") == "Начато: future_phase"
    assert stage_label("unknown_stage", "client") == "unknown_stage"


@pytest.fixture(scope="module")
def root():
    try:
        window = tk.Tk()
    except tk.TclError as error:
        pytest.skip(f"Tk display unavailable: {error}")
    window.withdraw()
    yield window
    window.destroy()


def pump_until(root, predicate, timeout=3):
    limit = time.monotonic() + timeout
    while time.monotonic() < limit:
        root.update()
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError("Tk callback did not complete")


def test_window_async_refresh_filter_details_empty_and_identity_guard(root):
    release = Event()
    calls = []

    def request():
        calls.append(True)
        assert release.wait(3)
        return payload()

    window = TripLogWindow(root, request, dict(IDENTITY, pickup_s=80))
    window.withdraw()
    try:
        root.update()
        assert window.loading and str(window.refresh_button["state"]) == "disabled"
        window.reload()
        assert len(calls) == 1
        release.set()
        pump_until(root, lambda: not window.loading)
        assert window.events == payload()["events"]
        assert window.event_table.set("0", "stage_label") == "HTTP-ответ получен Android"
        assert [window.event_items[iid]["event_id"] for iid in window.event_table.get_children()] == ["one", "two", "three"]
        window.trace_filter.set("req-1")
        window._render_events()
        assert len(window.event_table.get_children()) == 2
        window.event_table.selection_set("1")
        window._event_detail()
        assert "Обработка сервера" in window.detail_text.get("1.0", "end")
        attrs = [window.attributes.item(iid, "values") for iid in window.attributes.get_children()]
        assert any("pickup_s" in row[0] and row[1] == "80" for row in attrs)
        wrong = deepcopy(payload())
        wrong["events"][0]["run_id"] = "other-run"
        with pytest.raises(ValueError, match="другой поездке"):
            window._receive(wrong)
        assert window.events == payload()["events"]
        empty = dict(payload(), events=[], summary={}, truncated=False)
        window._receive(empty)
        assert "Логов пока нет" in window.notice["text"]
        assert not window.event_table.get_children()
        assert window.trace_filter.get() == "Все запросы"
    finally:
        release.set()
        window.close()


def test_window_error_and_close_during_fetch_never_call_destroyed_tk(root):
    window = TripLogWindow(root, Mock(side_effect=RuntimeError("Сервер остановлен")), IDENTITY)
    window.withdraw()
    pump_until(root, lambda: not window.loading)
    assert "Сервер остановлен" in window.notice["text"]
    assert str(window.refresh_button["state"]) == "normal"
    release = Event()
    started = Event()
    finished = Event()

    def request():
        started.set()
        release.wait(3)
        finished.set()
        return payload()

    window.request = request
    window.reload()
    assert started.wait(3)
    window.close()
    release.set()
    assert finished.wait(3)
    root.update()
    assert window.closed


def test_trip_table_actions_do_not_fall_back_to_another_selected_driver(root, monkeypatch):
    from driver_demand import server_panel

    panel = server_panel.ServerPanel.__new__(server_panel.ServerPanel)
    panel.root = root
    panel.snapshot = {"simulation": {"run_id": "new-run"}}
    panel.controller = Mock()
    frame = ttk.Frame(root)
    panel._trips(frame)
    panel.claims.update_rows([dict(IDENTITY, assigned_driver_id="23357")], lambda row: row["order_id"])
    panel.claims.tree.selection_set("100")
    opened = Mock()
    monkeypatch.setattr(server_panel, "TripLogWindow", opened)
    monkeypatch.setattr(server_panel.messagebox, "showinfo", Mock())
    panel.trip_detail(None, use_claim_selection=False)
    opened.assert_not_called()
    panel.trip_detail()
    selected = opened.call_args.args[2]
    assert selected["run_id"] == "run-one"
    opened.call_args.args[1]()
    panel.controller.api.assert_called_once_with("trips/100/logs?run_id=run-one&driver_id=23357", timeout=20)
    assert panel.claims.tree.bind("<Double-1>") and panel.claims.tree.bind("<Return>")
    assert panel.npc.tree.bind("<Double-1>") and panel.npc.tree.bind("<Return>")
    frame.destroy()
