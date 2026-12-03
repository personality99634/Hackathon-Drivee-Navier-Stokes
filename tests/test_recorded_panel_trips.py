"""Recorded trip diagnostics reuse the isolated, clock-aware viewer without live IO."""
from concurrent.futures import Future
from types import SimpleNamespace
import tkinter as tk
from unittest.mock import Mock

import pytest

from driver_demand import recorded_panel, trip_log_view


class ImmediateExecutor:
    def __init__(self, **kwargs):
        pass

    def submit(self, job):
        result = Future()
        try:
            result.set_result(job())
        except Exception as error:
            result.set_exception(error)
        return result

    def shutdown(self, **kwargs):
        pass


def trip(order_id, **extra):
    return {'order_id': order_id, 'run_id': 'run-1', 'assigned_driver_id': '007',
            'from_zone': '1', 'to_zone': '2', 'accepted_price': 300,
            'accepted_ts': '2025-12-10 12:00:04.000', **extra}


def state():
    return {'process_state': 'running', 'ready': True, 'recording': {'driver_id': '007'},
            'simulation': {'run_id': 'run-1', 'status': 'running', 'elapsed_seconds': 10,
                           'feed': {'orders': []}, 'notifications': []},
            'trips': {'active_order': trip('001'), 'queued_order': trip('002'),
                      'completed_orders': [trip('003', done_ts='2025-12-10 12:00:03.000')]}}


@pytest.fixture(scope='module')
def tk_root():
    try:
        root = tk.Tk()
    except tk.TclError as error:
        pytest.skip(str(error))
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def panel(tk_root, tmp_path, monkeypatch):
    root = tk.Toplevel(tk_root)
    root.withdraw()
    controller = Mock(root=tmp_path, config={'pairing_code': '1234'})
    controller.addresses.return_value = ['http://127.0.0.1:8002']
    controller.state.return_value = state()
    monkeypatch.setattr(recorded_panel, 'RecordedController', lambda *args: controller)
    monkeypatch.setattr(recorded_panel, 'ThreadPoolExecutor', ImmediateExecutor)
    monkeypatch.setattr(trip_log_view, 'ThreadPoolExecutor', ImmediateExecutor)

    class HiddenTripWindow(trip_log_view.TripLogWindow):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.withdraw()

    monkeypatch.setattr(recorded_panel, 'TripLogWindow', HiddenTripWindow)
    frame = recorded_panel.RecordedPanel(root, tmp_path)
    frame.after_cancel(frame._timer)
    frame.after_cancel(frame._poll_timer)
    frame.current = state()
    frame._render(frame.current)
    yield frame, controller
    frame.close()
    root.destroy()


def report(order='001', run='run-1'):
    identity = {'order_id': order, 'driver_id': '007', 'run_id': run}
    return {'trip': {**identity, 'status': 'accepted'}, 'events': [
        {**identity, 'event_id': 'c1', 'trace_id': 'trace-1', 'source': 'client', 'operation': 'accept',
         'stage': 'request_started', 'elapsed_ms': 100, 'recorded_at': '2026-12-04T03:00:02Z'},
        {**identity, 'event_id': 's1', 'trace_id': 'trace-1', 'source': 'server', 'operation': 'accept',
         'stage': 'http_response_ready', 'elapsed_ms': 7, 'duration_ms': 7, 'recorded_at': '2026-12-04T03:00:01Z'},
        {**identity, 'event_id': 'c2', 'trace_id': 'trace-1', 'source': 'client', 'operation': 'accept',
         'stage': 'trip_screen_ready', 'elapsed_ms': 350, 'duration_ms': 250, 'recorded_at': '2026-12-04T03:00:03Z'},
    ], 'summary': {'event_count': 3, 'client_events': 2, 'server_events': 1, 'trace_count': 1,
                  'max_elapsed_ms': 350, 'max_duration_ms': 250}, 'truncated': False}


def test_current_demo_trips_have_separate_tab_and_survive_feed_expiry(panel):
    frame, controller = panel
    assert [frame.content_tabs.tab(tab, 'text') for tab in frame.content_tabs.tabs()] == [
        'Лента и уведомления CSV', 'Поездки и задержки']
    assert frame.table.get_children() == ()  # Exact CSV feed is empty.
    assert list(frame.trip_table.get_children()) == ['001', '002', '003']
    assert frame.trip_table.set('002', 'status') == 'Следующий заказ'
    assert frame.trip_table.set('003', 'status') == 'Завершён'
    assert 'завершено: 1' in frame.trip_summary.cget('text')
    frame.trip_table.selection_set('002')
    next_state = state()
    next_state['trips']['active_order'] = next_state['trips']['queued_order']
    next_state['trips']['queued_order'] = None
    next_state['trips']['completed_orders'].append(trip('001', done_ts='2025-12-10 12:00:11.000'))
    frame._render(next_state)
    assert frame.trip_table.selection() == ('002',)
    assert frame.trip_table.set('002', 'status') == 'В поездке'
    assert not frame.trip_detail_button.instate(['disabled'])
    controller.trip_logs.assert_not_called()


def test_click_opens_actual_trip_view_with_separate_android_server_times(panel, monkeypatch):
    frame, controller = panel
    controller.trip_logs.return_value = report()
    monkeypatch.setattr(frame.trip_table, 'identify_row', lambda y: '001')
    window = frame._trip_clicked(SimpleNamespace(y=30))
    window.after_cancel(window.poll_job)
    window._drain()
    controller.trip_logs.assert_called_once_with('001', '007', 'run-1')
    assert len(window.event_table.get_children()) == 3
    assert window.event_table.set('0', 'source_label') == 'Android'
    assert window.event_table.set('1', 'source_label') == 'Сервер'
    assert window.event_table.set('0', 'elapsed') == '100 мс'
    assert window.event_table.set('1', 'elapsed') == '7 мс'
    assert window.trace_table.set('0', 'screen_duration') == '250 мс'
    assert window.trace_table.set('0', 'server_duration') == '7 мс'
    assert frame.trip_detail() is window  # The same click does not spawn another request/window.
    controller.trip_logs.assert_called_once()


def test_new_run_clears_previous_trips_and_closes_old_detail(panel):
    frame, controller = panel
    controller.trip_logs.return_value = report()
    frame.trip_table.selection_set('001')
    window = frame.trip_detail()
    changed = state()
    changed['simulation']['run_id'] = 'run-2'
    frame._render(changed)  # Delayed rows from run-1 must not leak into run-2.
    assert window.closed and frame.trip_windows == {}
    assert frame.trip_table.get_children() == () and frame.trip_rows == {}
    assert frame.trip_detail_button.instate(['disabled'])
    controller.stop.assert_not_called()


def test_mismatched_response_is_not_rendered_and_wrong_driver_row_is_not_shown(panel):
    frame, controller = panel
    controller.trip_logs.return_value = report(run='previous-run')
    frame.trip_table.selection_set('001')
    window = frame.trip_detail()
    window.after_cancel(window.poll_job)
    window._drain()
    assert not window.events and 'другой поездке' in window.notice.cget('text')
    changed = state()
    changed['trips']['queued_order']['assigned_driver_id'] = '999'
    frame._render(changed)
    assert '002' not in frame.trip_rows


def test_controller_detail_uses_authenticated_recorded_route_and_fixed_run(tmp_path, monkeypatch):
    controller = recorded_panel.RecordedController(tmp_path)
    verify = Mock(return_value=state())
    request = Mock(return_value=report())
    monkeypatch.setattr(controller, '_verify', verify)
    monkeypatch.setattr(controller, '_request', request)
    assert controller.trip_logs('001', '007', 'run-1')['trip']['order_id'] == '001'
    request.assert_called_once_with('/recorded/admin/trips/001?run_id=run-1', timeout=20)
    request.reset_mock()
    for driver, run in [('999', 'run-1'), ('007', 'previous-run')]:
        with pytest.raises(recorded_panel.RecordedControlError, match='изменился'):
            controller.trip_logs('001', driver, run)
    request.assert_not_called()
