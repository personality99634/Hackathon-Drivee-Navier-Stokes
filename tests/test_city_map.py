"""Distance reconstruction and replay overlays must preserve source semantics."""

import numpy as np
import pytest

from driver_demand.city_map import (
    archive_for_demo,
    build_layout,
    load_layout,
    map_routes,
)
from test_server_panel import admin
from test_replay_demo import replay, post


def distance_rows():
    points = np.array([[0.0, 0.0], [3.0, 0.0], [0.0, 4.0], [3.0, 4.0]])
    return [
        {
            "zone_a": str(i + 1),
            "zone_b": str(j + 1),
            "distance_km": float(np.linalg.norm(a - b)),
        }
        for i, a in enumerate(points)
        for j, b in enumerate(points)
    ]


def test_geometry_recovers_distances_and_is_independent_of_row_order():
    rows = distance_rows()
    layout = build_layout(rows)
    assert layout == build_layout(list(reversed(rows)))
    assert layout["georeferenced"] is False and layout["north_known"] is False
    points = np.array([[r["x_km"], r["y_km"]] for r in layout["zones"]])
    assert np.linalg.norm(points[0] - points[3]) == pytest.approx(5.0)
    assert layout["quality"]["max_error_m"] < 1e-8


@pytest.mark.parametrize(
    "problem",
    ["missing", "asymmetric", "negative", "nan", "diagonal", "conflicting", "zeros"],
)
def test_bad_distances_fail_instead_of_fabricating_a_map(problem):
    rows = distance_rows()
    if problem == "missing":
        rows.pop()
    if problem == "asymmetric":
        rows[1]["distance_km"] += 1
    if problem == "negative":
        rows[1]["distance_km"] = -1
    if problem == "nan":
        rows[1]["distance_km"] = float("nan")
    if problem == "diagonal":
        rows[0]["distance_km"] = 1
    if problem == "conflicting":
        rows.append(dict(rows[1], distance_km=10))
    if problem == "zeros":
        for row in rows:
            row["distance_km"] = 0
    with pytest.raises(ValueError):
        build_layout(rows)


def test_nonplanar_distances_report_distortion():
    rows = [
        {"zone_a": str(a), "zone_b": str(b), "km": 0 if a == b else 1}
        for a in range(4)
        for b in range(4)
    ]
    layout = build_layout(rows)
    assert layout["quality"]["normalized_stress"] > 0.1


def test_layout_uses_the_actual_archive_read_only(replay):
    runtime = replay["app"].state.demo
    assert archive_for_demo(runtime.store.path) == replay["source"]
    layout = load_layout(replay["source"])
    assert {r["zone"] for r in layout["zones"]} == {"1", "2"}
    assert layout["distances"]["1"]["2"] == 1
    # The replay fixture checks every source CSV, archive and weight checksum.


def test_map_tracks_claim_and_completion_without_original_driver_or_future_orders(
    replay,
):
    client, headers = admin(replay)

    def routes():
        data = client.get("/demo/admin/snapshot", headers=headers).json()
        return data, map_routes(data)

    data, current = routes()
    assert [r["key"] for r in current] == ["order:100"]
    assert sum(z["open_orders"] for z in data["zones"]) == 1
    post(replay, "/demo/orders/100/accept", {"price": 345})
    data, current = routes()
    assert [r["key"] for r in current] == ["client:100"]
    assert current[0]["assigned_driver_id"] == "23357"
    assert sum(z["open_orders"] for z in data["zones"]) == 0
    post(replay, "/demo/simulation", {"advance_seconds": 120})
    _, current = routes()
    assert not any(r["kind"] == "archive" and r["order_id"] == "100" for r in current)
    post(replay, "/demo/simulation", {"advance_seconds": 3600})
    _, current = routes()
    assert not any(r["order_id"] in {"100", "102", "103"} for r in current)


def test_map_shows_an_archive_trip_only_between_acceptance_and_completion(replay):
    client, headers = admin(replay)
    post(replay, "/demo/simulation", {"advance_seconds": 90})
    data = client.get("/demo/admin/snapshot", headers=headers).json()
    current = map_routes(data)
    assert [r["key"] for r in current] == ["archive:100"]
    assert current[0]["driver_id"] == "7"
    post(replay, "/demo/simulation", {"advance_seconds": 480})
    data = client.get("/demo/admin/snapshot", headers=headers).json()
    assert not any(r["order_id"] == "100" for r in map_routes(data))
