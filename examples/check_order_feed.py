"""Verify the complete distance-sorted feed against a real, isolated city replay."""

import hashlib
import json
from pathlib import Path
import sys
import time
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from driver_demand.server_control import ServerController


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def main():
    controller = ServerController(
        ROOT, port=8012, database=ROOT / "data/panel-check/automatic.sqlite3"
    )
    if controller.port_open():
        raise RuntimeError("Port 8012 is occupied; no existing server was touched")
    source = ROOT / "data/server/city-v1.sqlite3"
    source_hash = digest(source)
    token = ""

    def request(path, body=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        req = Request(
            controller.base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers,
        )
        with urlopen(req, timeout=90) as response:
            return json.loads(response.read())

    def check_feed(zone):
        started = time.perf_counter()
        feed = request("/demo/orders")
        elapsed = time.perf_counter() - started
        snapshot = controller.api("snapshot", timeout=90)
        available = [r for r in feed["orders"] if r["status"] == "open"]
        assert {r["order_id"] for r in available} == {
            r["order_id"] for r in snapshot["orders"]
        }
        assert len(available) == feed["available_count"]
        assert feed["sort"] == "pickup_distance_asc"
        distances = [r["pickup_km"] for r in available]
        known = [v for v in distances if v is not None]
        assert known == sorted(known)
        assert distances == known + [None] * (len(distances) - len(known))
        return feed, {
            "zone": zone,
            "available_count": len(available),
            "over_5_km": sum(v > 5 for v in known),
            "unknown_distance": len(distances) - len(known),
            "request_seconds": round(elapsed, 3),
            "order_ids": [r["order_id"] for r in available],
            "pickup_km": distances,
        }

    try:
        controller.start()
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            state = controller.status()
            if state["state"] == "running":
                break
            if state["state"] in {"stopped", "unavailable"}:
                raise RuntimeError(state.get("message", "Server failed to start"))
            time.sleep(1)
        else:
            raise RuntimeError("Server startup timed out")
        controller.api("simulation", {"at": "2025-12-16 08:51:05", "running": False})
        connected = request("/demo/connect", {
            "driver_id": "23357", "pairing_code": controller.config["pairing_code"]
        })
        token = connected["access_token"]
        request("/demo/state", {"zone": "1", "status": "available"})
        first, zone_one = check_feed("1")
        assert zone_one["available_count"] == 21
        assert zone_one["over_5_km"] > 0
        request("/demo/state", {"zone": "37", "status": "available"})
        second, zone_other = check_feed("37")
        assert zone_other["available_count"] == 21
        assert zone_one["order_ids"] != zone_other["order_ids"]
        selected = second["orders"][0]["order_id"]
        request(f"/demo/orders/{selected}/accept", {})
        active, in_trip = check_feed("37")
        assert len(active["orders"]) == 21 and in_trip["available_count"] == 20
        assert active["orders"][0]["order_id"] == selected
        assert active["orders"][0]["status"] == "accepted"
        assert digest(source) == source_hash
        report = {
            "scope": "isolated server 8012; real archive and saved models",
            "simulated_at": "2025-12-16 08:51:05",
            "zone_one": zone_one, "zone_other": zone_other, "during_trip": in_trip,
            "source_sha256_unchanged": True,
        }
        output = ROOT / "runs/order-feed"
        output.mkdir(parents=True, exist_ok=True)
        (output / "integration.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(report, ensure_ascii=True, indent=2), flush=True)
        print("PASS: complete city feed, distance ordering, district change, active trip", flush=True)
    finally:
        state = controller.status()
        if state["state"] == "running":
            controller.stop()


if __name__ == "__main__":
    main()
