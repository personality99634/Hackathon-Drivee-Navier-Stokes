"""Trip snapshots and diagnostics stay scoped to the owning driver/run."""
import asyncio

from fastapi.testclient import TestClient
import pytest

from driver_demand.tester_gateway import create_gateway
from test_demo_backend import demo, connect
from test_replay_demo import replay, seek, post
from test_server_panel import admin
from test_smart_offers import begin, poll, respond
from test_tester_gateway import config, exchange, fake_upstream


def fail(*args, **kwargs):
    raise AssertionError("Compact state must not load a feed or income report")


def event(run, **changes):
    return {"event_id": "phone-event-1", "trace_id": "phone-trace-1", "run_id": run,
            "order_id": "100", "operation": "accept", "stage": "trip_screen_ready",
            "elapsed_ms": 124.5, "duration_ms": 10.2, "status_code": 200,
            "detail": "screen attached", **changes}


def test_accept_snapshot_is_frozen_and_never_loads_full_feed(replay, monkeypatch):
    seek(replay, "12:01:30")
    rt, client = replay["app"].state.demo, replay["client"]
    monkeypatch.setattr(rt, "orders", fail)
    monkeypatch.setattr(rt, "income", fail)
    monkeypatch.setattr(rt.assistant.pricing, "quote", fail)
    card = rt._card
    def checked_card(*args, **kwargs):
        assert rt._syncing, "The snapshot must freeze nested clock reads"
        return card(*args, **kwargs)
    monkeypatch.setattr(rt, "_card", checked_card)
    response = client.post("/demo/orders/100/accept", json={"price": 333}, headers={"X-Trace-Id": "phone-trace-1"})
    assert response.status_code == 200, response.text
    snapshot = response.json()["trip_snapshot"]
    assert snapshot["run_id"] == snapshot["session"]["run_id"] == rt.run_id
    assert snapshot["session"]["active_order_id"] == snapshot["order"]["order_id"] == "100"
    assert snapshot["session"]["status"] == "on_trip"
    assert snapshot["order"]["offered_price"] == 333
    assert snapshot["session"]["simulated_at"] == response.json()["simulated_at"]
    assert client.get("/demo/trip-state").json() == snapshot
    completed = client.post("/demo/orders/100/complete", json={}).json()["trip_snapshot"]
    assert completed["order"] is None and completed["session"]["status"] == "available"


def test_legacy_compact_snapshot_is_supported_without_feed(demo, monkeypatch):
    _, _, _, app, client = demo
    headers = connect(client)
    session_run = client.get("/demo/session", headers=headers).json()["run_id"]
    order = client.get("/demo/orders", headers=headers).json()["orders"][0]
    rt = app.state.demo
    monkeypatch.setattr(rt, "orders", fail)
    monkeypatch.setattr(rt, "income", fail)
    result = client.post(f"/demo/orders/{order['order_id']}/accept", json={"price": 321}, headers=headers)
    assert result.status_code == 200, result.text
    snapshot = result.json()["trip_snapshot"]
    assert snapshot["session"]["active_order_id"] == snapshot["order"]["order_id"]
    assert snapshot["order"]["offered_price"] == 321
    assert snapshot["run_id"] == snapshot["session"]["run_id"] == session_run == "legacy"
    assert client.get("/demo/trip-state", headers=headers).json() == snapshot


def test_skip_snapshot_promotes_queue_without_returning_idle(replay):
    rt = begin(replay)
    offer = poll(replay)["offer"]
    assert respond(replay, offer, {"action": "accept"}).status_code == 200
    response = replay["client"].post("/demo/orders/100/skip", json={})
    assert response.status_code == 200, response.text
    snapshot = response.json()["trip_snapshot"]
    assert snapshot["order"]["order_id"] == snapshot["session"]["active_order_id"] == "101"
    assert snapshot["session"]["status"] == "on_trip"
    assert snapshot["session"]["queued_order_id"] is None


def test_telemetry_auth_dedup_validation_and_operator_isolation(replay):
    rt = begin(replay)
    client, operator_headers = admin(replay)
    item = event(rt.run_id)
    endpoint = f"/demo/admin/trips/100/logs?run_id={rt.run_id}&driver_id=23357"
    assert client.get(endpoint).status_code == 401
    assert client.get(endpoint, headers=operator_headers).json()["events"] == []
    for path in ("/demo/trip-state",):
        assert client.get(path, headers={"Authorization": ""}).status_code == 401
    assert client.post("/demo/telemetry", headers={"Authorization": ""}, json={"events": [item]}).status_code == 401
    assert client.post("/demo/telemetry", json={"events": [item]}).json() == {"accepted": 1, "duplicates": 0}
    assert client.post("/demo/telemetry", json={"events": [item, item]}).json() == {"accepted": 0, "duplicates": 2}
    report = client.get(endpoint, headers=operator_headers).json()
    assert report["trip"]["driver_id"] == "23357"
    assert report["summary"]["event_count"] == report["summary"]["client_events"] == 1
    assert report["events"][0]["source"] == "client"
    assert report["events"][0]["elapsed_ms"] == 124.5
    other = connect(client, "23358")
    assert client.post("/demo/telemetry", headers=other, json={"events": [item]}).status_code == 403
    assert client.post("/demo/telemetry", json={"events": [event("unknown-run")]}).status_code == 403
    # A rejected mixed batch is atomic: no valid event is committed ahead of the invalid one.
    mixed = [event(rt.run_id, event_id="mixed-valid"), event("unknown-run", event_id="mixed-invalid")]
    assert client.post("/demo/telemetry", json={"events": mixed}).status_code == 403
    assert not rt.store.rows("SELECT 1 FROM demo_trip_logs WHERE event_id='mixed-valid'")
    assert client.get(endpoint.replace("23357", "23358"), headers=operator_headers).status_code == 404
    for patch in ({"elapsed_ms": -1}, {"elapsed_ms": 86_400_001}, {"duration_ms": -1},
                  {"detail": "x" * 257}, {"stage": "bad stage"}, {"driver_id": "23358"}, {"operation": "audio_chunk"}):
        assert client.post("/demo/telemetry", json={"events": [event(rt.run_id, **patch)]}).status_code == 422
    assert client.post("/demo/telemetry", json={"events": [item] * 65}).status_code == 422
    assert client.post("/demo/telemetry", content=b" " * 65537, headers={"Content-Type": "application/json"}).status_code == 413
    redacted = event(rt.run_id, event_id="redacted", detail="Authorization: Bearer do-not-store-this")
    assert client.post("/demo/telemetry", json={"events": [redacted]}).status_code == 200
    assert client.get(endpoint, headers=operator_headers).json()["events"][-1]["detail"] == "[redacted]"
    # Local-only operator access cannot be opened with a known key over the LAN.
    with TestClient(replay["app"], client=("192.0.2.1", 1234)) as remote:
        assert remote.get(endpoint, headers=operator_headers).status_code == 403


def test_server_stages_correlate_and_run_history_is_retained(replay):
    seek(replay, "12:01:30")
    rt, client = replay["app"].state.demo, replay["client"]
    run = rt.run_id
    response = client.post("/demo/orders/100/accept", json={}, headers={"X-Trace-Id": "phone-trace-1", "X-Simulation-Run-Id": run})
    assert response.status_code == 200
    assert response.headers["X-Trace-Id"] == "phone-trace-1"
    client, headers = admin(replay)
    endpoint = f"/demo/admin/trips/100/logs?run_id={run}&driver_id=23357"
    report = client.get(endpoint, headers=headers).json()
    events = report["events"]
    assert {e["trace_id"] for e in events} == {"phone-trace-1"}
    assert {e["stage"] for e in events} >= {"http_received", "claim_commit_finished", "trip_snapshot_finished", "http_response_ready"}
    assert events[-1]["status_code"] == 200
    assert all(e["elapsed_ms"] >= 0 for e in events)
    assert all(e["source"] == "server" for e in events)
    seek(replay, "12:01:30")
    assert rt.run_id != run
    assert client.get(endpoint, headers=headers).json()["events"] == events
    stale = client.post("/demo/orders/100/accept", json={}, headers={"X-Simulation-Run-Id": run})
    assert stale.status_code == 409 and rt.active_order("23357") is None
    # Buffered client events from the old completed run still belong to the same driver.
    assert client.post("/demo/telemetry", json={"events": [event(run)]}).status_code == 200
    assert client.get(f"/demo/admin/trips/100/logs?run_id={rt.run_id}&driver_id=7", headers=headers).json()["events"] == []


def test_gateway_forwards_only_trip_diagnostics_and_safe_headers(tmp_path, config):
    calls = []
    with TestClient(create_gateway(config, tmp_path / "sessions.db", transport=fake_upstream(calls))) as client:
        token = exchange(client).json()["access_token"]
        headers = {"Authorization": "Bearer " + token, "X-Trace-Id": "phone-trace-1",
                   "X-Trip-Order-Id": "100", "X-Simulation-Run-Id": "run-1", "X-Demo-Admin-Key": "never-forward"}
        assert client.get("/demo/trip-state", headers=headers).status_code == 200
        assert client.post("/demo/telemetry", json={"events": [event("run-1")]}, headers=headers).status_code == 200
        forwarded = calls[-1][4]
        assert forwarded["x-trace-id"] == "phone-trace-1"
        assert forwarded["x-trip-order-id"] == "100"
        assert forwarded["x-simulation-run-id"] == "run-1"
        assert "x-demo-admin-key" not in forwarded
        count = len(calls)
        assert client.get("/demo/admin/trips/100/logs?run_id=run-1&driver_id=23357", headers=headers).status_code == 404
        assert len(calls) == count


def test_old_clients_work_polling_is_quiet_and_diagnostics_do_not_block_event_loop(replay, monkeypatch):
    seek(replay, "12:01:30")
    rt, client = replay["app"].state.demo, replay["client"]
    checked = set()
    def off_loop(owner, name):
        original = getattr(owner, name)
        def guarded(*args, **kwargs):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                checked.add(name)
            else:
                raise AssertionError(name + " ran blocking work on the ASGI event loop")
            return original(*args, **kwargs)
        monkeypatch.setattr(owner, name, guarded)
    for owner, name in ((rt.store, "authenticate"), (rt.store, "rows"), (rt, "active_order"),
                        (replay["app"].state.trip_logs, "record")):
        off_loop(owner, name)
    # Older APKs send no diagnostic headers and still receive the compact result.
    response = client.post("/demo/orders/100/accept", json={})
    assert response.status_code == 200 and response.json()["trip_snapshot"]["order"]["order_id"] == "100"
    before = len(rt.store.rows("SELECT 1 FROM demo_trip_logs"))
    for _ in range(3):
        assert client.get("/demo/trip-state").status_code == 200
    assert len(rt.store.rows("SELECT 1 FROM demo_trip_logs")) == before
    assert client.get("/demo/trip-state", headers={"X-Trace-Id": "reconcile-1"}).status_code == 200
    assert len(rt.store.rows("SELECT 1 FROM demo_trip_logs")) > before
    assert checked == {"authenticate", "rows", "active_order", "record"}


def test_assistant_and_speech_share_trace_without_logging_spoken_text(replay, monkeypatch):
    rt = begin(replay)
    app, client = replay["app"], replay["client"]
    monkeypatch.setattr(app.state.assistant, "answer", lambda driver, query: {"speech_text": "Готово"})
    def synthesize(text, output):
        output.write_bytes(b"RIFF-test-audio")
        return output
    monkeypatch.setattr("driver_demand.backend.api.synthesize", synthesize)
    headers = {"X-Trace-Id": "assistant-1", "X-Trip-Order-Id": "100", "X-Simulation-Run-Id": rt.run_id}
    result = client.post("/me/assistant", json={"text": "Служебная проверка", "order_id": "100"}, headers=headers)
    assert result.status_code == 200, result.text
    result = client.post("/me/speech", json={"text": "Private spoken text"}, headers=headers)
    assert result.status_code == 200 and result.content == b"RIFF-test-audio"
    rows = rt.store.rows("SELECT * FROM demo_trip_logs WHERE trace_id='assistant-1'")
    assert {row["operation"] for row in rows} == {"assistant", "speech"}
    assert {row["stage"] for row in rows} >= {"assistant_compute_finished", "speech_synthesis_finished"}
    assert all("Private spoken text" not in str(row) and "Служебная проверка" not in str(row) for row in rows)


def test_trip_quota_preserves_duplicate_retries_and_report_is_bounded(replay):
    rt = begin(replay)
    client, headers = admin(replay)
    assert client.post("/demo/telemetry", json={"events": [event(rt.run_id)]}).status_code == 200
    with rt.store.connect() as db:
        db.executemany("""INSERT INTO demo_trip_logs(event_id,trace_id,run_id,driver_id,order_id,
            source,stage,operation,recorded_at,elapsed_ms,detail)
            VALUES(?,'quota-test',?,'23357','100','client','request_started','accept',
            '2026-12-03T00:00:00+00:00',0,'')""",
            ((f"quota-{index}", rt.run_id) for index in range(9999)))
    assert client.post("/demo/telemetry", json={"events": [event(rt.run_id)]}).json() == {"accepted": 0, "duplicates": 1}
    assert client.post("/demo/telemetry", json={"events": [event(rt.run_id, event_id="over-quota")]}).status_code == 429
    report = client.get(f"/demo/admin/trips/100/logs?run_id={rt.run_id}&driver_id=23357", headers=headers).json()
    assert report["truncated"] and report["summary"]["event_count"] == len(report["events"]) == 2000
    assert report["events"][-1]["event_id"] == "quota-9998"


@pytest.mark.parametrize("operation", ["accept", "complete", "skip"])
def test_reset_after_middleware_check_rejects_mutation_under_runtime_lock(replay, monkeypatch, operation):
    from driver_demand.backend.demo_api import SimulationRequest
    from driver_demand.backend.trip_logs import _active_trace

    seek(replay, "12:01:30")
    rt, client = replay["app"].state.demo, replay["client"]
    old_run = rt.run_id
    original_accept = rt.accept
    if operation != "accept":
        original_accept("23357", "100", 333)
    logs = replay["app"].state.trip_logs
    original_record = logs.record
    reset_state = {}

    def reset_after_header_check(trace, stage, **kwargs):
        original_record(trace, stage, **kwargs)
        if stage != "http_received":
            return
        # This is precisely after middleware accepted the old run header and
        # before the endpoint can acquire its mutation lock. Reset is a separate
        # operator action, so it must not inherit the phone's tracing context.
        handle = _active_trace.set(None)
        try:
            rt.control(SimulationRequest(at="2025-12-10 12:01:30", running=False, speed=1))
            if operation != "accept":
                original_accept("23357", "100", 444)
            reset_state["run_id"] = rt.run_id
            reset_state["claims"] = rt.engine.claims("23357")
            reset_state["at"] = str(rt._at())
        finally:
            _active_trace.reset(handle)

    def forbidden_mutation(*args, **kwargs):
        raise AssertionError("An old-run request reached the new-run mutation")

    monkeypatch.setattr(logs, "record", reset_after_header_check)
    monkeypatch.setattr(rt, operation, forbidden_mutation)
    result = client.post(f"/demo/orders/100/{operation}", json={}, headers={
        "X-Trace-Id": "reset-race", "X-Simulation-Run-Id": old_run})
    assert result.status_code == 409, result.text
    assert rt.run_id == reset_state["run_id"] != old_run
    assert rt.engine.claims("23357") == reset_state["claims"]
    assert str(rt._at()) == reset_state["at"]
    recorded = rt.store.rows("SELECT * FROM demo_trip_logs WHERE trace_id='reset-race' ORDER BY seq")
    assert {row["run_id"] for row in recorded} == {old_run}
    assert [row["stage"] for row in recorded] == ["http_received", "http_response_ready"]
    assert recorded[-1]["status_code"] == 409
