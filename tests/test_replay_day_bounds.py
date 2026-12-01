"""A run selects a calendar day and starts at a chosen instant inside it."""

from types import SimpleNamespace

from fastapi import HTTPException
import pandas as pd
import pytest

from driver_demand.backend.demo_api import SimulationRequest
from driver_demand.backend.replay_runtime import ReplayRuntime
from driver_demand.data import timestamp
from test_replay_demo import DAY, advance, post, replay, seek


DAY_END = DAY + "23:59:59.999999999"


def resume(runtime):
    app = SimpleNamespace(
        state=SimpleNamespace(store=runtime.store, assistant=runtime.assistant)
    )
    return ReplayRuntime(app)


def test_midday_start_has_calendar_day_bounds_and_advance_stops_at_midnight(replay):
    initial = seek(replay, "16:25:46.751999999")
    assert initial["start_at"] == DAY + "16:25:46.751999999"
    assert initial["period_start"] == DAY + "00:00:00"
    assert initial["period_end"] == DAY_END
    assert initial["playback_end"] == DAY_END
    assert initial["period_finished"] is False
    assert initial["period_start_known"] is True
    final = advance(replay, 86400)
    assert final["simulated_at"] == DAY_END
    assert final["run_id"] == initial["run_id"]
    assert final["period_start"] == initial["period_start"]
    assert final["start_at"] == initial["start_at"]
    assert final["period_finished"] is True and final["running"] is False
    assert final["period_message"]
    # Repeated controls cannot start the following day or silently create a run.
    frozen = post(replay, "/demo/simulation", {"running": True, "advance_seconds": 1})
    assert frozen["simulated_at"] == DAY_END
    assert frozen["run_id"] == initial["run_id"]
    assert frozen["running"] is False
    following = post(
        replay, "/demo/simulation", {"at": "2025-12-11 08:00:00"}
    )
    assert following["period_start"] == "2025-12-11 00:00:00"
    assert following["start_at"] == "2025-12-11 08:00:00"
    assert following["run_id"] != initial["run_id"]
    assert following["period_finished"] is False


def test_running_clock_pauses_at_day_end_without_losing_last_fraction(replay, monkeypatch):
    seek(replay, "23:59:58.999999999")
    runtime = replay["app"].state.demo
    clock = [1000.0]
    monkeypatch.setattr(
        "driver_demand.backend.replay_runtime.time.monotonic", lambda: clock[0]
    )
    post(replay, "/demo/simulation", {"running": True, "speed": 60})
    clock[0] += 5
    assert runtime.now() == timestamp(DAY_END)
    assert runtime.running is False
    clock[0] += 3600
    assert runtime.now() == timestamp(DAY_END)


def test_restart_preserves_original_day_start_clock_and_paused_state(replay):
    initial = seek(replay, "08:30:00")
    advance(replay, 3600)
    runtime = replay["app"].state.demo
    runtime.running = True
    restored = resume(runtime)
    state = restored.simulation()
    assert state["start_at"] == DAY + "08:30:00"
    assert state["simulated_at"] == DAY + "09:30:00"
    assert state["period_start"] == initial["period_start"]
    assert state["run_id"] == initial["run_id"]
    assert state["running"] is False


def test_legacy_clock_beyond_saved_day_is_not_rewound_or_relabelled(replay):
    runtime = replay["app"].state.demo
    initial = runtime.simulation()
    # Simulate a clock produced by an older server which allowed many days.
    runtime.engine.advance("2025-12-12 09:00:00")
    restored = resume(runtime)
    state = restored.control(SimulationRequest(running=True, advance_seconds=60))
    assert state["simulated_at"] == "2025-12-12 09:00:00"
    assert state["period_start"] == DAY + "00:00:00"
    assert state["run_id"] == initial["run_id"]
    assert state["period_finished"] is True and state["running"] is False
    assert "Состояние сохранено" in state["period_message"]


def test_partial_archive_stops_earlier_but_keeps_full_day_period(replay):
    runtime = replay["app"].state.demo
    runtime.bounds["end"] = DAY + "15:30:00"
    state = advance(replay, 86400)
    assert state["period_end"] == DAY_END
    assert state["playback_end"] == DAY + "15:30:00"
    assert state["simulated_at"] == DAY + "15:30:00"
    assert state["period_finished"] is True
    assert "конец доступного архива" in state["period_message"]


def test_final_full_archive_day_is_not_reported_as_partial_due_to_precision(replay):
    initial = post(
        replay, "/demo/simulation", {"at": "2025-12-21 12:00:00"}
    )
    assert initial["playback_end"] == "2025-12-21 23:59:59.999999"
    assert initial["period_message"] is None
    final = advance(replay, 86400)
    assert final["simulated_at"] == initial["playback_end"]
    assert final["period_finished"] is True
    assert "сутки завершены" in final["period_message"]


@pytest.mark.parametrize("action", ["skip", "complete"])
def test_trip_time_jumps_cannot_cross_day_or_mutate_claims(replay, monkeypatch, action):
    runtime = replay["app"].state.demo
    # Keep the CSV duration; a long approach makes the actual completion fall
    # in the next day, even though the passenger requested the ride at noon.
    monkeypatch.setattr(runtime.assistant, "distance", lambda *args: (1.0, 720.0))
    post(replay, "/demo/orders/100/accept", {})
    claim = runtime.active_order("23357")
    assert runtime._due(claim) > timestamp(DAY_END)
    assert runtime._due(claim) < timestamp(runtime.bounds["end"])
    before_clock = runtime.engine.snapshot()
    before_claims = runtime.engine.claims()
    before_states = runtime.store.rows("SELECT * FROM demo_replay_client_states")
    response = replay["client"].post(f"/demo/orders/100/{action}", json={})
    assert response.status_code == 409
    assert "выбранных суток" in response.json()["detail"]
    assert runtime.engine.snapshot() == before_clock
    assert runtime.engine.claims() == before_claims
    assert runtime.store.rows("SELECT * FROM demo_replay_client_states") == before_states
    assert runtime.store.rows("SELECT COUNT(*) n FROM demo_smart_offers")[0]["n"] == 0


def test_finished_run_rejects_acceptance_and_smart_responses_before_mutation(replay):
    runtime = replay["app"].state.demo
    advance(replay, 86400)
    before = runtime.engine.snapshot()
    with pytest.raises(HTTPException) as accept_error:
        runtime.accept("23357", "100", None)
    assert accept_error.value.status_code == 409
    assert "сутки завершены" in accept_error.value.detail
    with pytest.raises(HTTPException) as smart_error:
        runtime.respond_smart_offer("23357", "expired-offer", SimpleNamespace())
    assert smart_error.value.status_code == 409
    assert "сутки завершены" in smart_error.value.detail
    assert runtime.smart_offer("23357")["offer"] is None
    assert runtime.process_notifications() == 0
    assert runtime.notifications("23357", runtime._at()) == []
    assert runtime.engine.snapshot() == before
    assert runtime.engine.claims() == []


def test_midnight_boundary_trip_finishes_inside_day_and_archive_error_is_preserved(
    replay, monkeypatch
):
    runtime = replay["app"].state.demo
    at = runtime._at()
    # Arrange a pickup whose completion is the final whole second of the day.
    due = timestamp(DAY + "23:59:59")
    pickup_seconds = (due - at).total_seconds() - 300
    original_distance = runtime.assistant.distance
    monkeypatch.setattr(
        runtime.assistant, "distance", lambda *args: (1.0, pickup_seconds / 60)
    )
    post(replay, "/demo/orders/100/accept", {})
    monkeypatch.setattr(runtime.assistant, "distance", original_distance)
    original = runtime.bounds["end"]
    runtime.bounds["end"] = str(due - pd.Timedelta(seconds=1))
    response = replay["client"].post("/demo/orders/100/complete", json={})
    assert response.status_code == 409
    assert response.json()["detail"] == "Окончание поездки за пределами доступного архива"
    runtime.bounds["end"] = original
    result = post(replay, "/demo/orders/100/complete", {})
    assert result["simulated_at"] == str(due)
    assert runtime.active_order("23357") is None
    assert runtime.engine.order("100")["status"] == "completed"
