"""Integration tests use a private tiny CSV archive; original files stay intact."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from driver_demand.backend.city_replay import CityReplay
from driver_demand.backend.demo_api import SmartOfferRequest, prepare_demo_database
from driver_demand.backend.smart_offers import SmartOffers
from driver_demand.backend.storage import Store
from driver_demand.backend.schemas import DriverProfile
from driver_demand.data import DataError, timestamp
from test_replay_demo import DAY, advance, post, replay, seek  # shared archive fixture


def begin(data, remaining=120, pickup_seconds=300):
    seek(data, "12:01:30")
    rt = data["app"].state.demo
    # Deliberately give the first driver a recorded waiting/pickup interval so
    # order 101 is open throughout the tested near-dropoff time boundaries.
    rt.engine.claim("100", "23357", pickup_km=0, pickup_seconds=pickup_seconds)
    rt._put_state("23357", "on_trip", "1", "100")
    rt._sync(force=True)
    advance(data, 300 + pickup_seconds - remaining)
    return rt


def poll(data):
    response = data["client"].get("/demo/smart-offer")
    assert response.status_code == 200, response.text
    return response.json()


def respond(data, offer, body):
    return data["client"].post(f'/demo/smart-offer/{offer["id"]}/respond', json=body)


@pytest.mark.parametrize(
    "remaining,shown", [(181, False), (180, True), (60, True), (59, False)]
)
def test_inclusive_one_to_three_minutes_and_dropoff_economics(replay, remaining, shown):
    rt = begin(replay, remaining)
    profile = rt.store.profile("23357")
    # Profitable from B=2, not from the driver's earlier zone 1.
    rt.store.update_profile(
        "23357", profile.model_copy(update={"minimum_net_per_hour": 3000})
    )
    candidate = rt.engine.order("101")
    assert not rt._card("23357", candidate)["profitable"]
    result = poll(replay)
    assert bool(result["offer"]) is shown
    if shown:
        offer = result["offer"]
        assert offer["order"]["from_zone"] == rt.active_order("23357")["to_zone"] == "2"
        assert offer["order"]["profitable"]
        assert offer["remaining_seconds"] == remaining
        assert 29 <= offer["ttl_seconds"] <= 30
        assert offer["pickup_minutes"] == 0
        assert offer["total_pickup_minutes"] == remaining / 60
        assert offer["pickup_estimate_count"] == 0
        assert offer["speech_text"].startswith("Выгодный заказ: 2 в 1,")
        assert "подача 0 метров" in offer["speech_text"]
        assert len(offer["speech_text"].split()) <= 10
    assert rt.engine.order("102") is None  # archived cancellation never offered


def test_nearby_candidates_are_not_filtered_by_income_threshold(replay):
    rt = begin(replay)
    profile = rt.store.profile("23357")
    rt.store.update_profile(
        "23357", profile.model_copy(update={"minimum_net_per_hour": 100000})
    )
    offer = poll(replay)["offer"]
    assert offer["order"]["profitable"] is False
    assert not offer["speech_text"].startswith("Выгодный заказ")
    assert len(offer["speech_text"].split()) <= 12
    rt.store.update_profile("23357", profile)
    # Zone 1 is linked to destination 2, so an adjacent pickup is eligible too.
    begin(replay, remaining=180, pickup_seconds=2250)
    assert [r["order_id"] for r in rt.engine.orders()] == ["104"]
    offer = poll(replay)["offer"]
    assert offer["order"]["order_id"] == "104"
    assert offer["order"]["from_zone"] == "1"
    assert offer["pickup_estimate_source"] == "zone_distances.csv"


@pytest.mark.parametrize("action", ["accept", "bid"])
def test_feed_nearby_offer_accepts_directly_without_a_current_trip(replay, action):
    seek(replay, "12:01:30")
    rt = replay["app"].state.demo
    rt.store.update_profile("23357", rt.store.profile("23357").model_copy(
        update={"minimum_net_per_hour": 100000}))
    offer = poll(replay)["offer"]
    assert offer["context_kind"] == "feed" and offer["current_order_id"] is None
    assert offer["origin_zone"] == "1" and offer["order"]["order_id"] == "100"
    assert offer["order"]["profitable"] is False
    assert rt.validate_smart_offer("23357", offer["id"])["remaining_seconds"] > 0
    body = {"action": action}
    if action == "bid":
        body["price"] = 222
    result = respond(replay, offer, body)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "accepted" and result.json()["queued_order"] is None
    snapshot = result.json()["trip_snapshot"]
    assert snapshot["order"]["order_id"] == "100"
    assert snapshot["session"]["active_order_id"] == "100"
    assert snapshot["session"]["queued_order_id"] is None and snapshot["run_id"] == rt.run_id
    assert rt.active_order("23357")["order_id"] == "100"
    assert rt.smart_offers.queued("23357") is None
    assert result.json()["accepted_price"] == (222 if action == "bid" else offer["order"]["offered_price"])


def test_fifth_neighbor_is_not_near_and_missing_links_are_not_invented(replay):
    seek(replay, "12:05:01")
    rt = replay["app"].state.demo
    rt.assistant.distances = {("1", str(zone)): float(zone) for zone in (3, 4, 5, 6)}
    rt.assistant.distances[("1", "2")] = 10
    assert poll(replay)["offer"] is None  # The only open pickup is the fifth neighbor, 2.
    rt.assistant.distances[("1", "2")] = 1
    offer = poll(replay)["offer"]
    assert offer["order"]["from_zone"] == "2"
    del rt.assistant.distances[("1", "2")]
    with pytest.raises(HTTPException):
        rt.validate_smart_offer("23357", offer["id"])
    assert respond(replay, offer, {"action": "accept"}).status_code == 409
    assert poll(replay)["offer"] is None


def test_feed_voice_context_expires_when_driver_moves_or_starts_a_trip(replay):
    seek(replay, "12:01:30")
    rt = replay["app"].state.demo
    offer = poll(replay)["offer"]
    rt._put_state("23357", "available", "2")
    with pytest.raises(HTTPException):
        rt.validate_smart_offer("23357", offer["id"])
    assert respond(replay, offer, {"action": "accept"}).status_code == 409
    assert rt.active_order("23357") is None
    seek(replay, "12:01:30")
    offer = poll(replay)["offer"]
    post(replay, "/demo/orders/100/accept", {})
    with pytest.raises(HTTPException):
        rt.validate_smart_offer("23357", offer["id"])
    assert respond(replay, offer, {"action": "accept"}).status_code == 409


@pytest.mark.parametrize("entry_point", ["poll", "respond", "voice"])
def test_open_nearby_offer_survives_profitability_threshold_changes(replay, entry_point):
    rt = begin(replay)
    offer = poll(replay)["offer"]
    assert offer["order"]["profitable"] is True
    profile = rt.store.profile("23357")
    rt.store.update_profile(
        "23357", profile.model_copy(update={"minimum_net_per_hour": 100000})
    )

    # Profitability controls the badge and phrasing, never proximity eligibility.
    if entry_point == "poll":
        assert poll(replay)["offer"]["id"] == offer["id"]
    elif entry_point == "respond":
        assert respond(replay, offer, {"action": "accept"}).json()["status"] == "queued"
    else:
        assert rt.validate_smart_offer("23357", offer["id"])["remaining_seconds"] > 0
    assert rt.active_order("23357")["order_id"] == "100"
    assert rt.engine.order("101")["status"] == ("queued" if entry_point == "respond" else "open")


def test_generated_narration_is_never_an_order_reply(replay):
    rt = begin(replay)
    offer = poll(replay)["offer"]
    # Use the actual runtime text, so a change in spoken notification wording
    # cannot silently turn speaker echo into a bid/acceptance command.
    response = respond(replay, offer, {"text": offer["speech_text"]})
    assert response.status_code == 422
    assert rt.engine.order(offer["order"]["order_id"])["status"] == "open"
    assert poll(replay)["offer"]["id"] == offer["id"]
    assert respond(replay, offer, {"text": "бери"}).json()["status"] == "queued"


@pytest.mark.parametrize("km,metres", [(3.962, 3962), (1.234, 1234), (0.012, 12)])
def test_smart_narration_uses_pickup_distance_with_short_phrase(replay, monkeypatch, km, metres):
    rt = begin(replay)
    estimate = rt.smart_offers._pickup

    def candidate(*args, **kwargs):
        return {**estimate(*args, **kwargs), "km": km}

    monkeypatch.setattr(rt.smart_offers, "_pickup", candidate)
    offer = poll(replay)["offer"]
    assert f"подача {metres} метров" in offer["speech_text"]
    assert len(offer["speech_text"].split()) <= 10
    assert offer["order"]["pickup_km"] == round(km, 2)


def test_thirty_wall_seconds_expiry_does_not_restart_on_poll(replay, monkeypatch):
    rt = begin(replay)
    clock = [1000.0]
    monkeypatch.setattr(
        "driver_demand.backend.smart_offers.time.monotonic", lambda: clock[0]
    )
    offer = poll(replay)["offer"]
    assert offer["ttl_seconds"] == 30
    clock[0] += 29.75
    again = poll(replay)["offer"]
    assert again["id"] == offer["id"]
    assert again["ttl_seconds"] == 0.25
    assert rt.validate_smart_offer("23357", offer["id"])["remaining_seconds"] == 0.25
    clock[0] += 0.25
    assert respond(replay, offer, {"action": "accept"}).status_code == 409
    assert poll(replay)["offer"] is None
    assert rt.active_order("23357")["order_id"] == "100"
    assert rt.engine.order("101")["status"] == "open"


def test_repeated_voice_validation_skips_pricing_and_keeps_offer_price_and_ttl(
    replay, monkeypatch
):
    rt = begin(replay)
    clock = [1000.0]
    monkeypatch.setattr(
        "driver_demand.backend.smart_offers.time.monotonic", lambda: clock[0]
    )
    quote = rt.assistant.pricing.quote
    quoted = []

    def counted_quote(row, *args, **kwargs):
        quoted.append(row["order_id"])
        return quote(row, *args, **kwargs)

    monkeypatch.setattr(rt.assistant.pricing, "quote", counted_quote)
    offer = poll(replay)["offer"]
    assert quoted == ["101"]
    assert offer["order"]["ai_recommended_price"] is not None
    assert offer["order"]["offered_price"] == 500
    assert offer["ttl_seconds"] == 30

    def forbidden_quote(*args, **kwargs):
        pytest.fail("Validating a pending voice offer must not rerun AI pricing")

    monkeypatch.setattr(rt.assistant.pricing, "quote", forbidden_quote)
    for elapsed in (0.5, 1.0, 4.0):
        clock[0] = 1000.0 + elapsed
        result = rt.validate_smart_offer("23357", offer["id"])
        assert result["remaining_seconds"] == 30 - elapsed
    again = poll(replay)["offer"]
    assert again["id"] == offer["id"]
    assert again["order"] == offer["order"]
    assert again["ttl_seconds"] == 26
    response = respond(replay, offer, {"action": "accept"})
    assert response.status_code == 200, response.text
    assert response.json()["accepted_price"] == 500


def test_skip_and_notification_toggle_deduplicate_and_leave_trip_untouched(replay):
    rt = begin(replay)
    offer = poll(replay)["offer"]
    assert respond(replay, offer, {"text": "пропускай"}).json()["status"] == "skipped"
    assert poll(replay)["offer"] is None
    assert rt.engine.order("101")["status"] == "open"
    # New run permits a new notification; turning off dismisses it permanently
    # for this current-trip/candidate pair even if the switch is turned on again.
    begin(replay)
    offer = poll(replay)["offer"]
    post(replay, "/demo/notifications", {"enabled": False})
    assert poll(replay)["offer"] is None
    assert respond(replay, offer, {"action": "accept"}).status_code == 409
    post(replay, "/demo/notifications", {"enabled": True})
    assert poll(replay)["offer"] is None
    assert rt.active_order("23357")["order_id"] == "100"


def test_disabled_driver_gets_no_offer_until_enabled(replay):
    begin(replay)
    post(replay, "/demo/notifications", {"enabled": False})
    assert poll(replay)["offer"] is None
    post(replay, "/demo/notifications", {"enabled": True})
    assert poll(replay)["offer"] is not None


@pytest.mark.parametrize("manual", [False, True])
def test_reservation_starts_after_dropoff_and_income_counts_once(replay, manual):
    rt = begin(replay)
    offer = poll(replay)["offer"]
    response = respond(replay, offer, {"text": "ставь двести двадцать два"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "queued" and result["accepted_price"] == 222
    assert rt.active_order("23357")["order_id"] == "100"
    assert rt.engine.order("101")["status"] == "queued"
    assert CityReplay(rt.store).order("101")["status"] == "queued"
    with pytest.raises(DataError):
        rt.engine.complete("101", "23357")
    assert rt.engine.stats()["active_trips"] == 1
    assert poll(replay)["queued_order"]["order_id"] == "101"
    assert replay["client"].get("/demo/session").json()["queued_order_id"] == "101"
    assert replay["client"].get("/demo/income").json()["completed_rides"] == 0
    assert rt.read_store.rows("SELECT COUNT(*) n FROM bids")[0]["n"] == 1
    with pytest.raises(DataError):
        CityReplay(rt.store).claim("101", "23358")
    # A second acceptance on the same notification is never a second claim.
    assert respond(replay, offer, {"action": "accept"}).status_code == 409
    if manual:
        post(replay, "/demo/orders/100/complete", {})
    else:
        advance(replay, 120)
    second = rt.active_order("23357")
    assert second["order_id"] == "101"
    assert second["claimed_ts"] == DAY + "12:11:30"
    assert rt.engine.order("100")["replay_done_ts"] == second["claimed_ts"]
    session = replay["client"].get("/demo/session").json()
    assert session["status"] == "on_trip" and session["zone"] == "2"
    assert session["queued_order_id"] is None
    assert replay["client"].get("/demo/income").json()["completed_rides"] == 1
    advance(replay, 500)
    income = replay["client"].get("/demo/income").json()
    assert income["completed_rides"] == 2
    assert rt.engine.order("101")["replay_done_ts"] == DAY + "12:19:50"
    assert rt.active_order("23357") is None
    assert replay["client"].get("/demo/income").json() == income
    # Original NPC would accept at 12:20; it cannot take an already reserved trip.
    advance(replay, 20)
    assert rt.engine.driver_state("7")["status"] == "idle"
    assert not any(
        e["order_id"] == "101" and e["kind"] == "order_accepted"
        for e in rt.engine.events(DAY + "12:19:00")
    )


def test_reserved_next_trip_suppresses_poll_without_selecting_new_candidates(replay, monkeypatch):
    rt = begin(replay)
    offer = poll(replay)["offer"]
    assert respond(replay, offer, {"action": "accept"}).json()["status"] == "queued"
    instant = rt._at()
    claims = rt.engine.claims("23357")

    def unexpected_candidate(*args, **kwargs):
        raise AssertionError("A full next-trip slot must not select another smart offer")

    monkeypatch.setattr(rt.smart_offers, "_select_card", unexpected_candidate)
    for _ in range(3):
        value = poll(replay)
        assert value["offer"] is None and value["queued_order"]["order_id"] == "101"
    assert rt.smart_offers.next_offer_at("23357", rt.active_order("23357")) is None
    assert rt.engine.claims("23357") == claims and rt._at() == instant


def test_large_step_completes_queue_chronologically_and_seek_discards_it(replay):
    rt = begin(replay)
    offer = poll(replay)["offer"]
    assert respond(replay, offer, {"action": "accept"}).status_code == 200
    advance(replay, 2000)
    claims = rt.engine.claims("23357")
    assert len(claims) == 2 and all(r["status"] == "completed" for r in claims)
    assert claims[1]["claimed_ts"] == claims[0]["replay_done_ts"] == DAY + "12:11:30"
    assert claims[1]["replay_done_ts"] == DAY + "12:19:50"
    begin(replay)
    offer = poll(replay)["offer"]
    respond(replay, offer, {"action": "accept"})
    seek(replay, "12:05:30")
    assert poll(replay)["queued_order"] is None
    assert rt.active_order("23357") is None
    assert rt.engine.order("101")["status"] == "open"
    assert respond(replay, offer, {"action": "accept"}).status_code == 409
    assert replay["client"].get("/demo/income").json()["completed_rides"] == 0


def test_other_driver_cannot_answer_offer_and_competing_claim_has_one_winner(replay):
    rt = begin(replay)
    offer = poll(replay)["offer"]
    other = post(
        replay, "/demo/connect", {"driver_id": "23358", "pairing_code": "123456"}
    )
    headers = {"Authorization": "Bearer " + other["access_token"]}
    url = f'/demo/smart-offer/{offer["id"]}/respond'
    assert (
        replay["client"]
        .post(url, json={"action": "accept"}, headers=headers)
        .status_code
        == 409
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        queued = pool.submit(respond, replay, offer, {"action": "accept"})
        taken = pool.submit(
            replay["client"].post, "/demo/orders/101/accept", json={}, headers=headers
        )
        results = [queued.result().status_code, taken.result().status_code]
    assert sorted(results) == [200, 409]
    claims = [r for r in rt.engine.claims() if r["order_id"] == "101"]
    assert len(claims) == 1
    assert rt.active_order("23357")["order_id"] == "100"
    assert poll(replay)["offer"] is None


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"action": "bid"},
        {"action": "accept", "price": 200},
        {"action": "skip", "price": 200},
        {"text": "бери", "action": "skip"},
        {"text": "бери", "price": 200},
        {"action": "bid", "price": 200.123},
        {"action": "bid", "price": float("inf")},
        {"action": "bid", "price": -1},
    ],
)
def test_request_requires_one_unambiguous_valid_command(body):
    with pytest.raises(ValidationError):
        SmartOfferRequest(**body)


def test_unknown_voice_response_keeps_offer_open(replay):
    begin(replay)
    offer = poll(replay)["offer"]
    response = respond(replay, offer, {"text": "какая погода"})
    assert response.status_code == 422
    assert poll(replay)["offer"]["id"] == offer["id"]


def test_restart_does_not_reissue_seen_offer(replay):
    rt = begin(replay)
    offer = poll(replay)["offer"]
    rt.smart_offers = SmartOffers(rt)
    assert poll(replay)["offer"] is None
    assert respond(replay, offer, {"action": "accept"}).status_code == 409


def test_pickup_uses_only_completed_past_csv_rows_and_excludes_stolen_npcs(tmp_path):
    source = Store(tmp_path / "source.sqlite3")
    with source.connect() as db:
        for key, zone, done, metres, seconds in [
            ("1", "2", "12:05:00", 300, 60),
            ("2", "2", "12:07:00", 700, 180),
            ("3", "2", "12:30:00", 9000, 900),  # not yet observed
            ("4", "1", "12:08:00", 8000, 800),  # wrong district
            ("5", "3", "12:08:00", 1000, None),  # speed fallback
        ]:
            db.execute(
                """INSERT INTO orders(order_id,created_ts,from_zone,to_zone,
                trip_distance_m,trip_duration_s,passenger_price,recommended_price,status,historical)
                VALUES(?, ?,?,'1',1000,300,200,200,'completed',1)""",
                (key, DAY + "11:00:00", zone),
            )
            db.execute(
                "INSERT INTO bids VALUES(?,?,?,200,?,?,'feed','done',?,?,?,NULL)",
                (
                    key,
                    "7",
                    DAY + "11:59:00",
                    metres,
                    seconds,
                    DAY + "12:00:00",
                    DAY + done,
                    DAY + done,
                ),
            )
    source.add_coverage(DAY + "00:00:00", "2025-12-11 00:00:00")
    store = Store(prepare_demo_database(source.path, tmp_path / "demo.sqlite3"))
    store.create_driver("23357", DriverProfile(average_speed_kmh=30))
    engine = CityReplay(store)
    engine.seek(DAY + "12:10:00")
    rt = SimpleNamespace(
        store=store,
        engine=engine,
        run_id=engine.snapshot()["run_id"],
        _at=lambda: timestamp(engine.snapshot()["at"]),
    )
    offers = SmartOffers(rt)
    estimate = offers._estimate("23357", "2")
    assert estimate["count"] == 2 and estimate["km"] == 0.5 and estimate["minutes"] == 2
    assert estimate["source"] == "bids.csv"
    fallback = offers._estimate("23357", "3")
    assert fallback["km"] == 1 and fallback["minutes"] == 2
    # Taking order 1 suppresses its recorded pickup/completion in this run.
    engine.seek(DAY + "11:59:30")
    rt.run_id = engine.snapshot()["run_id"]
    engine.claim("1", "23357")
    engine.advance(DAY + "12:10:00")
    estimate = offers._estimate("23357", "2")
    assert estimate["count"] == 1 and estimate["km"] == 0.7 and estimate["minutes"] == 3
