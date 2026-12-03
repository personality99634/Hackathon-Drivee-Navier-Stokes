import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from driver_demand.tester_gateway import MAX_BODY, create_gateway
from test_replay_demo import replay


@pytest.fixture
def config():
    return {
        "upstream": "http://127.0.0.1:8000",
        "upstream_pairing_code": "123456",
        "control_key": "control-" + "a" * 40,
        "testers": {
            "23357": {"code": "first-personal-invite-123"},
            "23358": {"code": "second-personal-invite-456"},
        },
    }


def exchange(client, driver="23357", code="first-personal-invite-123"):
    return client.post(
        "/demo/connect", json={"driver_id": driver, "pairing_code": code}
    )


def fake_upstream(calls):
    def fetch(origin, method, path, query, body, headers):
        calls.append((method, path, query, body, headers))
        if path == "/demo/connect":
            driver = json.loads(body)["driver_id"]
            return (
                200,
                json.dumps(
                    {"driver_id": driver, "access_token": "backend-token-" + driver}
                ).encode(),
                {"Content-Type": "application/json"},
            )
        return 200, b'{"ok":true}', {"Content-Type": "application/json"}

    return fetch


def test_voice_ui_plans_are_forwarded_only_with_public_credentials(tmp_path, config):
    calls = []
    with TestClient(create_gateway(config, tmp_path / "sessions.db", transport=fake_upstream(calls))) as client:
        body = {"text": "прими первый заказ", "context": {"run_id": "run-1", "screen": "orders",
                "orders": [{"order_id": "100", "profitable": True}]}}
        assert client.post("/demo/voice-command", json=body).status_code == 401
        token = exchange(client).json()["access_token"]
        result = client.post("/demo/voice-command", json=body, headers={"Authorization": "Bearer " + token})
        assert result.status_code == 200
        assert calls[-1][1] == "/demo/voice-command" and json.loads(calls[-1][3]) == body
        assert client.get("/demo/voice-command", headers={"Authorization": "Bearer " + token}).status_code == 404


def test_individual_codes_cannot_select_another_driver_or_use_the_local_pairing_code(
    tmp_path, config
):
    calls = []
    with TestClient(
        create_gateway(config, tmp_path / "sessions.db", transport=fake_upstream(calls))
    ) as client:
        for driver, code in [
            ("23357", "123456"),
            ("23358", "first-personal-invite-123"),
            ("unknown", "first-personal-invite-123"),
        ]:
            assert exchange(client, driver, code).status_code == 401
        assert not calls
        result = exchange(client)
        assert result.status_code == 200
        assert json.loads(calls[0][3]) == {
            "driver_id": "23357",
            "pairing_code": "123456",
        }


@pytest.mark.parametrize(
    "path",
    [
        "/demo/admin/snapshot",
        "/demo/admin/shutdown",
        "/admin/drivers",
        "/events/orders",
        "/docs",
        "/openapi.json",
        "/me/notifications/stream",
        "/demo/admin%2fsnapshot",
    ],
)
def test_administrative_and_unlisted_paths_are_never_forwarded(tmp_path, config, path):
    calls = []
    with TestClient(
        create_gateway(config, tmp_path / "sessions.db", transport=fake_upstream(calls))
    ) as client:
        for method in ["GET", "POST", "PUT"]:
            response = client.request(
                method,
                path,
                headers={"X-Admin-Key": "known", "X-Demo-Admin-Key": "known"},
            )
            assert response.status_code == 404
    assert not calls


def test_only_gateway_issued_tokens_are_accepted_and_proxy_headers_are_removed(
    tmp_path, config
):
    calls = []
    with TestClient(
        create_gateway(config, tmp_path / "sessions.db", transport=fake_upstream(calls))
    ) as client:
        assert (
            client.get(
                "/demo/session", headers={"Authorization": "Bearer local-driver-token"}
            ).status_code
            == 401
        )
        token = exchange(client).json()["access_token"]
        headers = {
            "Authorization": "Bearer " + token,
            "X-Demo-Admin-Key": "secret",
            "X-Admin-Key": "secret",
            "X-Forwarded-For": "127.0.0.1",
            "CF-Connecting-IP": "127.0.0.1",
        }
        assert client.get("/demo/session", headers=headers).status_code == 200
        assert calls[-1][4] == {"authorization": "Bearer " + token, "accept": "*/*"}


def test_voice_payload_query_and_session_close_work_with_public_credentials(
    tmp_path, config
):
    calls = []
    with TestClient(
        create_gateway(config, tmp_path / "sessions.db", transport=fake_upstream(calls))
    ) as client:
        token = exchange(client).json()["access_token"]
        voice_body = {"smart_offer_id": "active-offer-123"}
        assert (
            client.post(
                "/me/voice/sessions",
                json=voice_body,
                headers={"Authorization": "Bearer " + token},
            ).status_code
            == 200
        )
        assert json.loads(calls[-1][3]) == voice_body
        headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/octet-stream",
        }
        pcm = b"\x00\x01" * 16000
        result = client.post(
            "/me/voice/sessions/abc-123/audio?sequence=4", content=pcm, headers=headers
        )
        assert result.status_code == 200
        assert calls[-1][2] == "sequence=4" and calls[-1][3] == pcm
        assert (
            client.delete("/me/voice/sessions/abc-123", headers=headers).status_code
            == 200
        )
        assert (
            client.post(
                "/me/speech", content=b"x" * (MAX_BODY + 1), headers=headers
            ).status_code
            == 413
        )


def test_sessions_persist_and_changing_an_invitation_revokes_its_old_tokens(
    tmp_path, config
):
    path = tmp_path / "sessions.db"
    with TestClient(
        create_gateway(config, path, transport=fake_upstream([]))
    ) as client:
        token = exchange(client).json()["access_token"]
    with TestClient(
        create_gateway(config, path, transport=fake_upstream([]))
    ) as client:
        assert (
            client.get(
                "/demo/session", headers={"Authorization": "Bearer " + token}
            ).status_code
            == 200
        )
    config["testers"]["23357"]["code"] = "replacement-invitation-789"
    with TestClient(
        create_gateway(config, path, transport=fake_upstream([]))
    ) as client:
        assert (
            client.get(
                "/demo/session", headers={"Authorization": "Bearer " + token}
            ).status_code
            == 401
        )


def test_connection_attempts_are_rate_limited_and_do_not_reach_the_model(
    tmp_path, config
):
    calls = []
    with TestClient(
        create_gateway(config, tmp_path / "sessions.db", transport=fake_upstream(calls))
    ) as client:
        for i in range(30):
            assert exchange(client, code="wrong").status_code == 401
        assert exchange(client).status_code == 429
    assert not calls


def test_local_control_needs_a_separate_secret_and_known_local_origin(tmp_path, config):
    stopped = []
    app = create_gateway(
        config,
        tmp_path / "sessions.db",
        transport=fake_upstream([]),
        stop_callback=lambda: stopped.append(True),
    )
    with TestClient(app) as client:
        assert client.post("/__local/stop").status_code == 404
        assert (
            client.post(
                "/__local/stop", headers={"X-Tester-Control": config["control_key"]}
            ).status_code
            == 200
        )
    assert stopped == [True]
    with TestClient(app, client=("192.0.2.5", 1234)) as remote:
        assert (
            remote.post(
                "/__local/stop", headers={"X-Tester-Control": config["control_key"]}
            ).status_code
            == 404
        )
    assert stopped == [True]


def test_two_testers_reach_real_backend_as_different_drivers(replay, tmp_path, config):
    backend = replay["client"]

    def forward(origin, method, path, query, body, headers):
        result = backend.request(
            method, path + ("?" + query if query else ""), content=body, headers=headers
        )
        return (
            result.status_code,
            result.content,
            {"Content-Type": result.headers["content-type"]},
        )

    with TestClient(
        create_gateway(config, tmp_path / "sessions.db", transport=forward)
    ) as client:
        token1 = exchange(client).json()["access_token"]
        token2 = exchange(client, "23358", "second-personal-invite-456").json()[
            "access_token"
        ]
        for driver, token in [("23357", token1), ("23358", token2)]:
            headers = {"Authorization": "Bearer " + token}
            assert (
                client.get("/demo/session", headers=headers).json()["driver_id"]
                == driver
            )
            assert client.get("/demo/orders", headers=headers).status_code == 200
        assert token1 != token2


def test_driver_map_through_gateway_is_authenticated_read_only_and_personal(
    replay, tmp_path, config
):
    backend = replay["client"]
    forwarded = []

    def forward(origin, method, path, query, body, headers):
        forwarded.append((method, path))
        result = backend.request(
            method, path + ("?" + query if query else ""), content=body, headers=headers
        )
        return (
            result.status_code,
            result.content,
            {"Content-Type": result.headers["content-type"]},
        )

    with TestClient(
        create_gateway(config, tmp_path / "map-sessions.db", transport=forward)
    ) as client:
        assert client.get("/demo/map").status_code == 401
        assert not forwarded
        first = {"Authorization": "Bearer " + exchange(client).json()["access_token"]}
        second = {
            "Authorization": "Bearer "
            + exchange(client, "23358", "second-personal-invite-456").json()[
                "access_token"
            ]
        }
        assert (
            client.post(
                "/demo/state", json={"zone": "2", "status": "available"}, headers=second
            ).status_code
            == 200
        )
        own = client.get("/demo/map", headers=first)
        other = client.get("/demo/map", headers=second)
        assert own.status_code == other.status_code == 200
        assert own.json()["zones"] == other.json()["zones"]
        assert own.json()["driver_zone"] == "1"
        assert other.json()["driver_zone"] == "2"
        assert "source_database" not in own.text
        before = len(forwarded)
        assert client.post("/demo/map", headers=first, json={}).status_code == 404
        assert client.get("/demo/map/admin", headers=first).status_code == 404
        assert len(forwarded) == before


def test_smart_offer_round_trip_through_gateway_keeps_driver_ownership(
    replay, tmp_path, config
):
    from test_smart_offers import begin

    runtime = begin(replay, remaining=240)
    backend = replay["client"]

    def forward(origin, method, path, query, body, headers):
        result = backend.request(method, path, content=body, headers=headers)
        return (
            result.status_code,
            result.content,
            {"Content-Type": result.headers["content-type"]},
        )

    with TestClient(
        create_gateway(config, tmp_path / "smart-sessions.db", transport=forward)
    ) as client:
        assert client.get("/demo/smart-offer").status_code == 401
        first = {"Authorization": "Bearer " + exchange(client).json()["access_token"]}
        second = {
            "Authorization": "Bearer "
            + exchange(client, "23358", "second-personal-invite-456").json()[
                "access_token"
            ]
        }
        skip_path = "/demo/orders/100/skip"
        assert client.post(skip_path, json={}).status_code == 401
        before_skip = runtime._at()
        assert client.post(skip_path, json={}, headers=second).status_code == 409
        assert runtime._at() == before_skip
        skipped = client.post(skip_path, json={}, headers=first)
        assert skipped.status_code == 200, skipped.text
        assert skipped.json()["outcome"] == "smart_offer"
        assert skipped.json()["smart_offer"]["remaining_seconds"] == 180
        offer_response = client.get("/demo/smart-offer", headers=first)
        assert offer_response.status_code == 200
        offer = offer_response.json()["offer"]
        assert offer is not None
        assert offer["id"] == skipped.json()["smart_offer"]["id"]
        path = f"/demo/smart-offer/{offer['id']}/respond"
        assert (
            client.post(path, json={"action": "accept"}, headers=second).status_code
            == 409
        )
        result = client.post(path, json={"text": "ставь двести"}, headers=first)
        assert result.status_code == 200, result.text
        assert result.json()["status"] == "queued"
        assert result.json()["accepted_price"] == 200
        assert runtime.active_order("23357")["order_id"] == "100"
        assert (
            client.get("/demo/smart-offer", headers=first).json()["queued_order"][
                "order_id"
            ]
            == "101"
        )
