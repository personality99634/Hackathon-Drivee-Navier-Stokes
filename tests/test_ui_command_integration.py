"""Production route wiring and atomic run guards, using a tiny synthetic archive."""

from test_replay_demo import replay, seek


def test_production_route_and_mutations_reject_old_voice_run(replay):
    app, client = replay["app"], replay["client"]
    app.state.ui_commands.router = type("Router", (), {"route": lambda self, text: {
        "status": "matched", "action": "accept_order",
        "selector": {"kind": "ordinal", "index": 1}}})()
    old_run = app.state.demo.run_id
    body = {"text": "Прими первый заказ", "context": {"run_id": old_run,
            "screen": "orders", "orders": [{"order_id": "100", "profitable": True}]}}
    result = client.post("/demo/voice-command", json=body)
    assert result.status_code == 200 and result.json()["order_id"] == "100"
    assert not app.state.demo.engine.claims("23357")
    seek(replay, "12:00:30")
    assert client.post("/demo/voice-command", json=body).json()["status"] == "clarify"
    for action in ("accept", "complete", "skip"):
        result = client.post(f"/demo/orders/100/{action}", json={"run_id": old_run})
        assert result.status_code == 409, result.text
        assert not app.state.demo.engine.claims("23357")
    run = app.state.demo.run_id
    accepted = client.post("/demo/orders/100/accept", json={"run_id": run})
    assert accepted.status_code == 200, accepted.text
    completed = client.post("/demo/orders/100/complete", json={"run_id": run})
    assert completed.status_code == 200, completed.text


def test_voice_plan_trip_stages_are_recorded_without_speech_body(replay):
    app, client = replay["app"], replay["client"]
    app.state.ui_commands.router = type("Router", (), {"route": lambda self, text: {
        "status": "matched", "action": "current_zone"}})()
    run = app.state.demo.run_id
    result = client.post("/demo/voice-command", json={"text": "секретная личная фраза",
        "context": {"run_id": run, "screen": "details", "selected_order_id": "100"}},
        headers={"X-Trace-Id": "voice-test-trace", "X-Trip-Order-Id": "100", "X-Simulation-Run-Id": run})
    assert result.status_code == 200 and result.headers["X-Trace-Id"] == "voice-test-trace"
    events = app.state.trip_logs.report("100", "23357", run)["events"]
    assert {e["stage"] for e in events} >= {"voice_route_started", "voice_route_finished",
                                           "voice_context_started", "voice_context_finished"}
    assert all(e["operation"] == "voice_command" and "секретная" not in e["detail"] for e in events)
