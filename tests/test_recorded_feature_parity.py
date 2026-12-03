"""Replay user commands through both routing layers, with an isolated fake clock.

No live recording, microphone, speech engine, or downloaded model is started.
The recorded session supplied these short feature names and ASR-quoted tabs;
passing only explicit requested_action buttons would not exercise the failure.
"""

import pytest

from driver_demand.backend.recorded_recommendations import RecordedRecommendations
from driver_demand.backend.ui_commands import UiCommandRouter
from test_recorded_assistant import service
from test_recorded_recommendations import priors
from test_recorded_shift import folder
from test_ui_commands import NoEncoder


@pytest.mark.parametrize(('text', 'action'), [
    ('Выгодный район.', 'waiting_zone'),
    ('Выгодный район после высадки', 'after_dropoff'),
    ('Выгодный заказ', 'orders'),
    ('Когда начать смену', 'shift_plan'),
    ('План смены', 'shift_plan'),
    ('Ставка AI', 'bid'),
    ('Перерыв', 'break'),
    ('Итоги смены', 'daily_report'),
])
def test_spoken_feature_names_reach_recommendations_without_mutating_recording(service, tmp_path, text, action):
    svc, _, model = service
    svc.router = UiCommandRouter(NoEncoder())
    svc.recommendations = RecordedRecommendations(svc.runtime, model, priors(tmp_path))
    before = svc.runtime.snapshot()
    svc.capture('actual-speech', text, text, svc.wall_ms())
    result = svc.command({'source': 'voice', 'speech_event_id': 'actual-speech',
        'context': {'run_id': before['run_id'], 'screen': 'details',
                    'selected_order_id': '001', 'dropoff_zone': '2'}})
    assert result['status'] == 'ok', result
    assert result['ui_action'] == 'assistant'
    assert result['assistant_result']['action'] == action
    assert result['assistant_result']['available']
    assert result['speech_text'] != 'Повторите одну команду: например, «прими первый заказ».'
    assert svc.runtime.snapshot() == before
    assert svc.runtime.actions() == []


def test_real_quoted_second_tab_request_reaches_navigation(service):
    svc, _, _ = service
    svc.router = UiCommandRouter(NoEncoder())
    text = 'Перейди во вторую вкладку "Доходы".'
    svc.capture('navigation-speech', text, text, svc.wall_ms())
    result = svc.command({'source': 'voice', 'speech_event_id': 'navigation-speech',
                         'context': {'run_id': svc.runtime.run_id, 'screen': 'orders'}})
    assert result['ui_action'] == 'income'
    assert result['speech_text'] == 'Открываю доходы.'
    assert svc.runtime.actions() == []


def test_short_profitable_order_request_cannot_be_confused_with_acceptance(service):
    svc, _, _ = service
    svc.router = UiCommandRouter(NoEncoder())
    text = 'Бери выгодный заказ'
    svc.capture('ambiguous-speech', text, text, svc.wall_ms())
    result = svc.command({'source': 'voice', 'speech_event_id': 'ambiguous-speech',
                         'context': {'run_id': svc.runtime.run_id, 'screen': 'orders'}})
    assert result['status'] == 'clarify'
    assert svc.runtime.actions() == []
    assert svc.trips.snapshot()['active_order'] is None
