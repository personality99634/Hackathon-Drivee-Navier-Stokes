"""Verify the driver map against the actual archive on an isolated demo server."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import time

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from driver_demand.city_map import load_layout
from driver_demand.server_control import ServerController


def sha256(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def main():
    source = ROOT / "data/server/city-v1.sqlite3"
    before = sha256(source)
    expected = load_layout(source)
    controller = ServerController(
        ROOT, port=8012, database=ROOT / "data/panel-check/automatic.sqlite3"
    )
    if controller.port_open():
        raise RuntimeError("Port 8012 is occupied; no existing server was touched")
    try:
        controller.start()
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            status = controller.status()
            if status["state"] == "running":
                break
            if status["state"] in {"stopped", "unavailable"}:
                raise RuntimeError(status.get("message", "Server failed to start"))
            time.sleep(1)
        else:
            raise RuntimeError("Server startup timed out")
        controller.api("simulation", {"at": "2025-12-16 08:51:05", "running": False})
        with httpx.Client(base_url=controller.base, timeout=90, trust_env=False) as client:
            assert client.get("/demo/map").status_code == 401
            connected = client.post("/demo/connect", json={
                "driver_id": "23357", "pairing_code": controller.config["pairing_code"]
            })
            connected.raise_for_status()
            client.headers["Authorization"] = "Bearer " + connected.json()["access_token"]
            results = []
            for zone in ("1", "37"):
                state = client.post("/demo/state", json={"zone": zone, "status": "available"})
                state.raise_for_status()
                started = time.perf_counter()
                response = client.get("/demo/map")
                response.raise_for_status()
                elapsed = time.perf_counter() - started
                actual = response.json()
                assert actual["zones"] == expected["zones"]
                assert actual["distance_sha256"] == expected["distance_sha256"]
                assert actual["driver_zone"] == zone
                assert actual["georeferenced"] is False
                assert actual["coordinate_system"] == "relative_km"
                assert "source_database" not in actual and "distances" not in actual
                feed = client.get("/demo/orders")
                feed.raise_for_status()
                order = feed.json()["orders"][0]
                known = {item["zone"] for item in actual["zones"]}
                markers = {"driver": zone, "A": order["from_zone"], "B": order["to_zone"]}
                assert set(markers.values()) <= known
                results.append({
                    "order_id": order["order_id"], "markers": markers,
                    "map_zones": len(known), "response_bytes": len(response.content),
                    "request_seconds": round(elapsed, 3),
                })
        assert sha256(source) == before
        report = {
            "scope": "isolated HTTP server, real archive geometry and order feed",
            "simulated_at": "2025-12-16 08:51:05", "checks": results,
            "distance_sha256": expected["distance_sha256"],
            "source_sha256_unchanged": True,
        }
        output = ROOT / "runs/order-details"
        output.mkdir(parents=True, exist_ok=True)
        (output / "map-api.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(report, ensure_ascii=True, indent=2), flush=True)
        print("PASS: map authentication, shared geometry, driver and A/B markers", flush=True)
    finally:
        if controller.status()["state"] == "running":
            controller.stop()


if __name__ == "__main__":
    main()
