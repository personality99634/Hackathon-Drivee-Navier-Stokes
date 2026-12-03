"""Driver map geometry is source-faithful, cached, and separated from user state."""

import json
import sqlite3
from types import SimpleNamespace

from driver_demand.backend import demo_map
from driver_demand.backend.demo_map import DriverMap
from driver_demand.backend.storage import Store
from driver_demand.city_map import load_layout
from test_demo_backend import demo, connect
from test_replay_demo import advance, post, replay, sha


GEOMETRY_FIELDS = {
    "version",
    "method",
    "coordinate_system",
    "georeferenced",
    "north_known",
    "distance_sha256",
    "zones",
    "quality",
}


def test_authenticated_map_matches_actual_archive_without_private_payload(replay):
    runtime = replay["app"].state.demo
    # A local copy can differ; the map must still use the actual replay archive.
    with runtime.store.connect() as db:
        db.execute("UPDATE distances SET km=9 WHERE zone_a<>zone_b")
    expected = load_layout(replay["source"])
    response = replay["client"].get("/demo/map")
    assert response.status_code == 200, response.text
    data = response.json()
    assert set(data) == GEOMETRY_FIELDS | {"driver_zone", "simulated_at", "run_id"}
    assert {key: data[key] for key in GEOMETRY_FIELDS} == {
        key: expected[key] for key in GEOMETRY_FIELDS
    }
    assert data["georeferenced"] is False and data["north_known"] is False
    assert data["coordinate_system"] == "relative_km"
    assert data["driver_zone"] == "1"
    session = replay["client"].get("/demo/session").json()
    assert data["simulated_at"] == session["simulated_at"]
    assert data["run_id"] == session["run_id"]
    assert "source_database" not in response.text
    assert "driver_id" not in response.text
    assert str(replay["source"]) not in response.text
    assert len(response.content) < 2000


def test_map_requires_demo_driver_before_loading_geometry(replay, monkeypatch):
    def forbidden(*args):
        raise AssertionError("Unauthenticated calls must not load the map")

    monkeypatch.setattr(demo_map, "load_layout", forbidden)
    runtime = replay["app"].state.demo
    not_demo = runtime.store.create_driver("23359")
    for authorization in ("", "Bearer invalid", "Bearer " + not_demo):
        response = replay["client"].get(
            "/demo/map", headers={"Authorization": authorization}
        )
        assert response.status_code == 401


def test_map_caches_geometry_but_not_zone_clock_or_driver_identity(replay, monkeypatch):
    actual_loader = demo_map.load_layout
    loaded = []

    def counted(source):
        loaded.append(source)
        return actual_loader(source)

    monkeypatch.setattr(demo_map, "load_layout", counted)
    first = replay["client"].get("/demo/map").json()
    second_driver = post(
        replay, "/demo/connect", {"driver_id": "23358", "pairing_code": "123456"}
    )
    second_headers = {"Authorization": "Bearer " + second_driver["access_token"]}
    changed = replay["client"].post(
        "/demo/state",
        json={"zone": "2", "status": "available"},
        headers=second_headers,
    )
    assert changed.status_code == 200
    advance(replay, 30)
    # A query parameter cannot select another driver's state.
    own = replay["client"].get("/demo/map?driver_id=23358").json()
    other = replay["client"].get("/demo/map", headers=second_headers).json()
    assert own["driver_zone"] == "1" and other["driver_zone"] == "2"
    assert own["simulated_at"] == other["simulated_at"] != first["simulated_at"]
    assert own["zones"] == other["zones"] == first["zones"]
    assert loaded == [replay["source"]]
    assert "23358" not in json.dumps(own)


def test_map_cache_is_per_application_and_cannot_be_mutated_by_callers(replay, tmp_path):
    current = replay["app"].state.demo_map
    original = current.snapshot("23357")
    changed = current.snapshot("23357")
    changed["zones"][0]["x_km"] = 9999
    assert current.snapshot("23357") == original

    other_source = Store(tmp_path / "other-archive.sqlite3")
    with other_source.connect() as db:
        db.executemany(
            "INSERT INTO distances VALUES(?,?,?)",
            [("1", "1", 0), ("2", "2", 0), ("1", "2", 7), ("2", "1", 7)],
        )
    before = sha(other_source.path)
    runtime = SimpleNamespace(
        engine=SimpleNamespace(source_path=other_source.path),
        session=lambda driver: {
            "zone": "2",
            "simulated_at": "2025-12-11 13:00:00",
            "run_id": "other",
        },
    )
    other = DriverMap(runtime).snapshot("private-driver")
    assert other["distance_sha256"] != original["distance_sha256"]
    assert other["zones"] != original["zones"]
    assert other["driver_zone"] == "2" and other["run_id"] == "other"
    assert current.snapshot("23357") == original
    assert sha(other_source.path) == before


def test_unavailable_geometry_has_safe_error_and_can_retry(replay, monkeypatch):
    loader = demo_map.load_layout

    def broken(source):
        raise sqlite3.OperationalError("private path: " + str(source))

    monkeypatch.setattr(demo_map, "load_layout", broken)
    response = replay["client"].get("/demo/map")
    assert response.status_code == 503
    assert "private path" not in response.text
    assert str(replay["source"]) not in response.text
    monkeypatch.setattr(demo_map, "load_layout", loader)
    assert replay["client"].get("/demo/map").status_code == 200


def test_legacy_demo_resolves_its_own_archive_with_session_run_id(demo):
    source, _, _, _, client = demo
    before = sha(source.path)
    headers = connect(client)
    response = client.get("/demo/map", headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["distance_sha256"] == load_layout(source.path)["distance_sha256"]
    session = client.get("/demo/session", headers=headers).json()
    assert data["driver_zone"] == "1" and data["run_id"] == session["run_id"] == "legacy"
    assert sha(source.path) == before
