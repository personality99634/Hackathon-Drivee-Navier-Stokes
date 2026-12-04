"""Frozen-screen selection, isolation and bounded read-only UI voice plans."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import sqlite3
from types import SimpleNamespace

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
import pytest

from driver_demand.backend import ui_command_api
from driver_demand.backend.schemas import DriverProfile
from driver_demand.backend.ui_command_api import VoiceCommandRequest, install_ui_commands
from test_smart_voice_validation import runtime, forbidden


class Router:
    def __init__(self):
        self.command = {"status": "matched", "action": "accept_order",
                        "selector": {"kind": "ordinal", "index": 1}}

    def route(self, text):
        return dict(self.command)


@pytest.fixture
def api(runtime):
    router = Router()
    app = FastAPI()
    tokens = {}
    for driver, zone in [("7", "1"), ("8", "2")]:
        tokens[driver] = runtime.store.create_driver(driver, DriverProfile(home_zone=zone))
    runtime._put_state("8", "available", "2")

    def authenticated(authorization: str = Header(default="")):
        kind, _, token = authorization.partition(" ")
        driver = runtime.store.authenticate(token) if kind.lower() == "bearer" else None
        if not driver:
            raise HTTPException(401, "Нужно подключиться")
        return driver

    install_ui_commands(app, runtime, authenticated, router=router)
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer " + tokens["8"]
        yield SimpleNamespace(runtime=runtime, app=app, client=client, router=router, tokens=tokens)


def request(api, **context):
    return {"text": "Прими первый заказ", "context": {
        "run_id": api.runtime.run_id, "screen": "orders",
        "orders": [{"order_id": "102", "profitable": False},
                   {"order_id": "101", "profitable": True}], **context}}


def plan(api, *, driver=None, **context):
    headers = {"Authorization": "Bearer " + api.tokens[driver]} if driver else None
    result = api.client.post("/demo/voice-command", json=request(api, **context), headers=headers)
    assert result.status_code == 200, result.text
    return result.json()


def test_requires_authentication(api):
    del api.client.headers["Authorization"]
    assert api.client.post("/demo/voice-command", json=request(api)).status_code == 401
    api.client.headers["Authorization"] = "Bearer unknown"
    assert api.client.post("/demo/voice-command", json=request(api)).status_code == 401


def test_first_order_uses_frozen_client_order_not_archive_order(api):
    result = plan(api)
    assert result["status"] == "matched" and result["order_id"] == "102"
    assert result["run_id"] == api.runtime.run_id
    assert set(result["timing"]) == {"route_ms", "validation_ms", "total_ms"}


def test_first_profitable_filters_frozen_badges_without_new_ranking(api):
    api.router.command["selector"]["profitable"] = True
    result = plan(api)
    assert result["status"] == "matched" and result["order_id"] == "101"
    # A model's current classification must not replace the badge the driver saw.
    assert plan(api, orders=[{"order_id": "102", "profitable": True}])["order_id"] == "102"


@pytest.mark.parametrize("selector", [
    {"kind": "ordinal", "index": 3}, {"kind": "ordinal", "index": 0},
    {"kind": "ordinal", "index": -1}, {"kind": "ordinal", "index": True},
    {"kind": "ordinal", "index": 2, "profitable": True},
    {"kind": "current"}, {"kind": "next"}, {"kind": "id", "order_id": "999"},
])
def test_missing_or_ambiguous_selection_never_guesses(api, selector):
    api.router.command["selector"] = selector
    result = plan(api)
    assert result["status"] == "clarify" and result["order_id"] is None


def test_selected_card_is_explicit_current_target(api):
    api.router.command["selector"] = {"kind": "current"}
    result = plan(api, screen="details", selected_order_id="101")
    assert result["status"] == "matched" and result["order_id"] == "101"


def test_assistant_current_requires_an_explicit_selected_card(api):
    api.router.command["selector"] = {"kind": "current"}
    assert plan(api, screen="assistant")["status"] == "clarify"
    result = plan(api, screen="assistant", selected_order_id="101")
    assert result["status"] == "matched" and result["order_id"] == "101"
    api.runtime.engine.claim("101", "9")
    assert plan(api, screen="assistant", selected_order_id="101")["status"] == "clarify"


@pytest.mark.parametrize("action", ["complete_trip", "skip_trip"])
def test_assistant_over_owned_trip_can_plan_its_completion(api, action):
    api.router.command = {"status": "matched", "action": action}
    result = plan(api, driver="7", screen="assistant", current_order_id="100")
    assert result["status"] == "matched" and result["order_id"] == "100"
    assert plan(api, screen="assistant", current_order_id="100")["status"] == "clarify"


@pytest.mark.parametrize("change", ["claimed", "archive_taken", "missing", "wrong_run", "db_run"])
def test_stale_first_order_is_rejected_without_falling_through_to_second(api, change):
    rt = api.runtime
    body = request(api)
    if change == "claimed":
        rt.engine.claim("102", "9")
    elif change == "archive_taken":
        rt.engine.advance("2025-12-10 12:22:00")
    elif change == "missing":
        body["context"]["orders"][0]["order_id"] = "999"
    elif change == "wrong_run":
        body["context"]["run_id"] = "old-run"
    else:
        rt.engine.seek("2025-12-10 12:09:00")
    result = api.client.post("/demo/voice-command", json=body).json()
    assert result["status"] == "clarify" and result["order_id"] is None


@pytest.mark.parametrize("action", ["complete_trip", "skip_trip", "open_order"])
def test_one_driver_cannot_target_another_drivers_trip(api, action):
    api.router.command = {"status": "matched", "action": action, "selector": {"kind": "current"}}
    result = plan(api, screen="trip", current_order_id="100")
    assert result["status"] == "clarify"
    assert api.runtime.engine.order("100")["assigned_driver_id"] == "7"


@pytest.mark.parametrize("action", ["complete_trip", "skip_trip", "open_order"])
def test_owned_active_trip_can_be_planned(api, action):
    api.router.command = {"status": "matched", "action": action, "selector": {"kind": "current"}}
    result = plan(api, driver="7", screen="trip", current_order_id="100")
    assert result["status"] == "matched" and result["order_id"] == "100"
    assert api.runtime.engine.order("100")["status"] == "accepted"


def test_active_driver_cannot_take_feed_order(api):
    result = plan(api, driver="7", screen="trip", current_order_id="100")
    assert result["status"] == "clarify"


def test_read_only_plans_do_not_wait_for_city_lock_or_call_models(api, monkeypatch):
    rt = api.runtime
    for obj, names in [(rt, ("_sync", "_at", "_card", "active_order")),
                       (rt.engine, ("connect", "claims", "order", "snapshot")),
                       (rt.store, ("connect", "profile"))]:
        for name in names:
            monkeypatch.setattr(obj, name, forbidden)
    value = VoiceCommandRequest(**request(api))
    with ThreadPoolExecutor(max_workers=1) as pool, rt.lock:
        result = pool.submit(api.app.state.ui_commands.plan, "8", value).result(timeout=2)
    assert result["status"] == "matched"


def test_validation_is_one_bounded_readonly_connection(api, monkeypatch):
    real_connect = sqlite3.connect
    connections, statements = [], []

    def connect(database, **kwargs):
        assert database.endswith("?mode=ro") and kwargs["uri"] is True
        assert 0 < kwargs["timeout"] <= 0.5
        db = real_connect(database, **kwargs)
        db.set_trace_callback(statements.append)
        connections.append(db)
        return db

    monkeypatch.setattr(ui_command_api.sqlite3, "connect", connect)
    result = api.app.state.ui_commands.plan("8", VoiceCommandRequest(**request(api)))
    assert result["status"] == "matched" and len(connections) == 1
    sql = [" ".join(item.upper().split()) for item in statements]
    assert "BEGIN" in sql and any("ATTACH DATABASE" in item and "?MODE=RO" in item for item in sql)
    assert not any(item.startswith(("INSERT", "UPDATE", "DELETE")) for item in sql)
    assert not any("DEMO_PROJECTION" in item for item in sql)
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")


def dump(path):
    with sqlite3.connect(path) as db:
        return "\n".join(db.iterdump())


def test_planning_actions_does_not_change_archive_claims_clock_state_or_notifications(api):
    before = dump(api.runtime.store.path)
    archive = hashlib.sha256(api.runtime.engine.source_path.read_bytes()).hexdigest()
    for command in [
        {"action": "accept_order", "selector": {"kind": "ordinal", "index": 1}},
        {"action": "bid_order", "selector": {"kind": "ordinal", "index": 1}, "price_mode": "explicit", "price": 200},
        {"action": "notifications", "enabled": False},
        {"action": "navigate", "tab": "income"},
    ]:
        api.router.command = {"status": "matched", **command}
        assert plan(api)["status"] == "matched"
    assert dump(api.runtime.store.path) == before
    assert hashlib.sha256(api.runtime.engine.source_path.read_bytes()).hexdigest() == archive


@pytest.mark.parametrize("price,mode,expected", [
    (200, "explicit", "matched"), (200.25, "explicit", "matched"),
    (None, "ai", "matched"), (None, "explicit", "clarify"),
    (-200, "explicit", "clarify"), (0, "explicit", "clarify"),
    (100001, "explicit", "clarify"), (200.333, "explicit", "clarify"),
    (float("inf"), "explicit", "clarify"), (float("nan"), "explicit", "clarify"),
    (True, "explicit", "clarify"),
])
def test_exact_bid_value_and_ai_plan_are_separate(api, price, mode, expected):
    api.router.command.update(action="bid_order", price_mode=mode, price=price)
    result = plan(api)
    assert result["status"] == expected
    if expected == "matched":
        assert result["price"] == price and result["price_mode"] == mode


def test_current_zone_comes_from_authenticated_driver_state(api):
    api.router.command = {"status": "matched", "action": "current_zone"}
    for driver, expected in [("7", "1"), ("8", "2")]:
        result = plan(api, driver=driver)
        assert result["status"] == "matched" and result["zone"] == expected
        assert expected in result["speech_text"]


@pytest.mark.parametrize("price,spoken_price", [(200.25, "200,25"), (99999.99, "99999,99")])
def test_trip_information_does_not_disclose_other_driver_trip(api, monkeypatch, price, spoken_price):
    api.router.command = {"status": "matched", "action": "trip_info"}
    original_order = api.runtime.engine._order

    def exact_quote(*args, **kwargs):
        order = original_order(*args, **kwargs)
        return {**order, "offered_price": price} if order and order["order_id"] == "100" else order

    monkeypatch.setattr(api.runtime.engine, "_order", exact_quote)
    result = plan(api, current_order_id="100")
    assert result["status"] == "matched" and result["order_id"] is None
    assert "нет" in result["speech_text"]
    own = plan(api, driver="7", current_order_id="100", screen="trip")
    assert own["order_id"] == "100" and "рублей" in own["speech_text"]
    assert own["remaining_minutes"] == 2
    assert f"{spoken_price} рублей" in own["speech_text"]
    assert len(own["speech_text"].split()) <= 12


def test_help_keeps_full_display_text_and_short_spoken_examples(api):
    api.router.command = {"status": "matched", "action": "help"}
    result = plan(api)
    assert result["status"] == "matched"
    assert result["speech_text"] == "Прими заказ. Предложи цену. Заверши поездку."
    assert len(result["speech_text"].split()) == 6
    assert "открыть карточку" in result["message"] and "назвать текущий район" in result["message"]


def test_queued_order_can_only_be_opened_by_its_driver(api):
    api.runtime.engine.claim("101", "7", after_order_id="100")
    api.router.command = {"status": "matched", "action": "open_order", "selector": {"kind": "next"}}
    assert plan(api, driver="7", screen="trip", current_order_id="100", queued_order_id="101")["order_id"] == "101"
    assert plan(api, queued_order_id="101")["status"] == "clarify"


@pytest.mark.parametrize("action,extra", [
    ("close", {}), ("navigate", {"tab": "orders"}), ("scroll", {"direction": "down"}),
])
def test_voice_cannot_escape_or_scroll_locked_trip_screen(api, action, extra):
    api.router.command = {"status": "matched", "action": action, **extra}
    assert plan(api, driver="7", screen="trip", current_order_id="100")["status"] == "clarify"


def test_router_clarification_and_assistant_fallback_do_not_validate_city(api, monkeypatch):
    monkeypatch.setattr(api.app.state.ui_commands, "_validate", forbidden)
    api.router.command = {"status": "clarify", "reason": "negated", "message": "Действие отменено."}
    result = plan(api)
    assert result["status"] == "clarify" and result["speech_text"] == "Действие отменено."
    api.router.command = {"status": "assistant", "text": "Где выгодный район?"}
    assert plan(api)["status"] == "assistant"


@pytest.mark.parametrize("change", ["duplicate", "oversized", "unknown_field", "bad_id", "long_text"])
def test_context_schema_is_bounded_and_strict(api, change):
    body = request(api)
    if change == "duplicate":
        body["context"]["orders"].append(body["context"]["orders"][0])
    elif change == "oversized":
        body["context"]["orders"] = [{"order_id": str(i)} for i in range(2001)]
    elif change == "unknown_field":
        body["context"]["driver_id"] = "7"
    elif change == "bad_id":
        body["context"]["selected_order_id"] = "../100"
    else:
        body["text"] = "а" * 501
    assert api.client.post("/demo/voice-command", json=body).status_code == 422


def test_run_change_during_read_rejects_plan(api, monkeypatch):
    original = api.runtime.engine._order

    def change(*args, **kwargs):
        row = original(*args, **kwargs)
        api.runtime.run_id = "new-run"
        return row

    monkeypatch.setattr(api.runtime.engine, "_order", change)
    assert plan(api)["status"] == "clarify"


@pytest.mark.parametrize("text,driver,screen,current,expected,order,price", [
    ("Эй, драйви, прими первый заказ", "8", "orders", None, "accept_order", "102", None),
    ("Эй, драйви, предложи первому выгодному заказу 200 рублей", "8", "orders", None, "bid_order", "101", 200),
    ("Эй, драйви, заверши поездку", "7", "trip", "100", "complete_trip", "100", None),
    ("Эй, драйви, в каком мы районе", "8", "orders", None, "current_zone", None, None),
    ("Не принимай первый заказ", "8", "orders", None, None, None, None),
    ("Прими первый заказ и поставь 200", "8", "orders", None, None, None, None),
])
def test_real_parser_contract_for_primary_requests_uses_fast_path(
    api, text, driver, screen, current, expected, order, price
):
    from driver_demand.backend.ui_commands import UiCommandRouter
    api.app.state.ui_commands.router = UiCommandRouter(encoder=SimpleNamespace(encode=forbidden))
    body = request(api, screen=screen, current_order_id=current)
    body["text"] = text
    result = api.client.post("/demo/voice-command", json=body,
                            headers={"Authorization": "Bearer " + api.tokens[driver]}).json()
    assert result["action"] == expected and result["order_id"] == order and result["price"] == price
    assert result["status"] == ("matched" if expected else "clarify")
