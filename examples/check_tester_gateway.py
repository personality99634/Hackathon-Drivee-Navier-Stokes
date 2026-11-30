"""Local integration only. This script never starts a tunnel or publishes data."""

import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi.testclient import TestClient
from driver_demand.tester_access import FOLDER, prepare
from driver_demand.tester_gateway import create_gateway
from driver_demand.server_control import ServerController


def main():
    config = prepare()
    controller = ServerController()
    before = controller.api("snapshot")
    report = {"scope": "loopback only; no tunnel started", "drivers": [], "checks": {}}
    app = create_gateway(config, FOLDER / "sessions.sqlite3")
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        apk = client.get("/demo/app.apk")
        apk.raise_for_status()
        local = ROOT / "android/app/build/outputs/apk/debug/app-debug.apk"
        assert (
            hashlib.sha256(apk.content).digest()
            == hashlib.sha256(local.read_bytes()).digest()
        )
        assert client.head("/demo/app.apk").status_code == 200
        report["checks"]["apk_matches_existing_build"] = True
        for path in [
            "/demo/admin/snapshot",
            "/admin/status",
            "/events/orders",
            "/docs",
            "/openapi.json",
            "/__local/status",
        ]:
            assert client.get(path).status_code == 404
        report["checks"]["administrative_paths_blocked"] = True
        for driver, invitation in config["testers"].items():
            bad = client.post(
                "/demo/connect",
                json={
                    "driver_id": driver,
                    "pairing_code": config["upstream_pairing_code"],
                },
            )
            assert bad.status_code == 401
            connected = client.post(
                "/demo/connect",
                json={"driver_id": driver, "pairing_code": invitation["code"]},
            )
            connected.raise_for_status()
            assert connected.json()["driver_id"] == driver
            headers = {"Authorization": "Bearer " + connected.json()["access_token"]}
            session = client.get("/demo/session", headers=headers)
            session.raise_for_status()
            assert session.json()["driver_id"] == driver
            for path in [
                "/demo/orders",
                "/demo/income",
                "/demo/simulation",
                "/me/notifications?after_id=0",
            ]:
                client.get(path, headers=headers).raise_for_status()
            report["drivers"].append(
                {
                    "driver_id": driver,
                    "session_orders_income_simulation_notifications": True,
                }
            )
        voice = client.post("/me/voice/sessions", json={}, headers=headers)
        voice.raise_for_status()
        ident = voice.json()["session_id"]
        try:
            pcm = client.post(
                "/me/voice/sessions/" + ident + "/audio?sequence=0",
                content=b"\0" * 32000,
                headers={**headers, "Content-Type": "application/octet-stream"},
            )
            pcm.raise_for_status()
            report["checks"]["voice_pcm_forwarding"] = True
        finally:
            client.delete(
                "/me/voice/sessions/" + ident, headers=headers
            ).raise_for_status()
    after = controller.api("snapshot")
    assert before["server"]["pid"] == after["server"]["pid"]
    assert before["simulation"]["run_id"] == after["simulation"]["run_id"]
    assert before["claims_total"] == after["claims_total"]
    report["checks"]["server_run_claims_preserved"] = True
    out = ROOT / "runs/tester-access"
    out.mkdir(parents=True, exist_ok=True)
    (out / "local-integration.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
