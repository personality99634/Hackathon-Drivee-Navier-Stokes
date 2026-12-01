"""Real-process/real-Tk integration check on an isolated archive copy.

This checks callbacks, widget state and geometry; it does not claim a human
visual review or OS-level mouse/keyboard automation.
"""

import hashlib
import argparse
import json
from pathlib import Path
import sys
import time
import tkinter as tk
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from driver_demand.server_control import ServerController
from driver_demand.server_panel import ServerPanel


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--review", action="store_true", help="Keep the isolated panel open for visual review after checks")
    args = parser.parse_args()
    output = ROOT / "runs/server-panel"
    output.mkdir(parents=True, exist_ok=True)
    inputs = [
        ROOT / "data/server/city-v1.sqlite3",
        *sorted((ROOT / "data/raw/drivee_case_data/data").glob("*.csv")),
        ROOT / "artifacts/city-v1/city.pt",
        ROOT / "artifacts/city-v1/pricing.pt",
    ]
    hashes = {str(p.relative_to(ROOT)): digest(p) for p in inputs}
    controller = ServerController(
        ROOT, port=8012, database=ROOT / "data/panel-check/automatic.sqlite3"
    )
    if controller.port_open():
        raise RuntimeError("Port 8012 is occupied; no existing service was touched")
    root = None
    panel = None
    report = {
        "scope": "isolated real server on port 8012; real Tk widgets",
        "visual_review": "not_run; use --review for a separate native-window check",
    }
    try:
        controller.start()
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            state = controller.status()
            if state["state"] == "running":
                break
            if state["state"] == "stopped":
                raise RuntimeError(controller.logs()[-3000:])
            time.sleep(1)
        else:
            raise RuntimeError("Server did not start: " + controller.logs()[-3000:])
        print("Isolated server started", flush=True)
        controller.api("simulation", {"at": "2025-12-15 15:30:00", "running": False})

        def post(path, body, token=None):
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = "Bearer " + token
            with urlopen(
                Request(
                    controller.base + path,
                    data=json.dumps(body).encode(),
                    headers=headers,
                ),
                timeout=45,
            ) as response:
                return json.loads(response.read())

        token = post(
            "/demo/connect",
            {"driver_id": "23357", "pairing_code": controller.config["pairing_code"]},
        )["access_token"]
        post("/demo/state", {"status": "available", "zone": "37"}, token)
        snapshot = controller.api("snapshot")
        report["initial"] = snapshot
        assert snapshot["clients_recently_seen"] == 1
        assert snapshot["simulation"]["stats"]["excluded_cancelled"] == 375025
        root = tk.Tk()
        root.withdraw()
        panel = ServerPanel(root, controller)
        panel._receive(({"state": "running", "snapshot": snapshot}, controller.logs()))
        root.update_idletasks()
        assert len(panel.orders.items) == len(snapshot["orders"])
        assert len(panel.drivers.items) == snapshot["drivers_total"]
        assert snapshot["orders_total"] == snapshot["simulation"]["stats"]["current_open_orders"]
        assert all(r["status"] == "open" for r in snapshot["orders"])
        assert all(r["status"] in {"available", "idle"} for r in snapshot["drivers"])
        assert len(panel.events.items) > 0
        details = controller.api("drivers/23357")
        panel._show_driver("23357", details)
        root.update_idletasks()
        for child in root.winfo_children():
            if isinstance(child, tk.Toplevel):
                child.destroy()

        def wait_ui(predicate, seconds=90):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                root.update()
                if not panel.busy and predicate():
                    return
                time.sleep(0.05)
            raise AssertionError("UI timed out: " + panel.notice.cget("text"))

        panel._buttons()
        run_id = snapshot["simulation"]["run_id"]
        panel.toggle_server()
        wait_ui(lambda: panel.server_state == "stopped")
        assert root.winfo_exists() and "disabled" in panel.play.state()
        assert panel.snapshot["simulation"]["run_id"] == run_id
        print(
            "Toggle OFF: server stopped, panel and last snapshot retained", flush=True
        )
        panel.toggle_server()
        wait_ui(lambda: panel.server_state == "running", seconds=150)
        assert panel.snapshot["simulation"]["run_id"] == run_id
        assert panel.snapshot["simulation"]["simulated_at"] == "2025-12-15 15:30:00"
        assert not panel.snapshot["simulation"]["running"]
        print("Toggle ON: same run resumed on pause", flush=True)
        panel.control({"advance_seconds": 60, "speed": 10})
        wait_ui(
            lambda: panel.snapshot["simulation"]["simulated_at"]
            == "2025-12-15 15:31:00"
        )
        assert panel.speed.get() == "10×"
        panel.toggle_play()
        wait_ui(lambda: panel.snapshot["simulation"]["running"])
        panel.toggle_play()
        wait_ui(lambda: not panel.snapshot["simulation"]["running"])
        report["control_cycle"] = "off/on, saved run, +1 minute, 10x, play/pause passed"
        # The entire selected CSV day is available before playback starts.
        controller.api("simulation", {"at": "2025-12-15 00:00:00", "running": False})
        day_chart = controller.api("snapshot", timeout=90)["throughput"]
        assert day_chart["start_at"] == "2025-12-15 00:00:00"
        assert day_chart["end_at"] == "2025-12-16 00:00:00"
        assert day_chart["source"] == "csv_archive"
        assert day_chart["totals"]["started"] > 0
        assert day_chart["totals"]["completed"] > 0
        controller.api("simulation", {"advance_seconds": 15 * 3600 + 31 * 60}, timeout=90)
        snapshot = controller.api("snapshot", timeout=90)
        panel._receive(({"state": "running", "snapshot": snapshot}, controller.logs()))
        panel.city_map.set_layout(panel._refresh_data()[2]["layout"])
        root.update_idletasks()
        throughput = snapshot["throughput"]
        assert throughput == day_chart
        for kind in ("started", "completed"):
            assert throughput["totals"][kind] > 0
            assert sum(row[kind] for row in throughput["buckets"]) == throughput["totals"][kind]
            assert throughput["buckets"][-1]["cumulative_" + kind] == throughput["totals"][kind]
        assert len(panel.drivers.items) == snapshot["drivers_total"]
        assert len(panel.orders.items) == snapshot["orders_total"]
        report["throughput"] = throughput
        report["final_snapshot"] = snapshot
        report["final_simulation"] = panel.snapshot["simulation"]
        report["widget_checks"] = {
            "orders": len(panel.orders.items),
            "drivers": len(panel.drivers.items),
            "events": len(panel.events.items),
            "driver_detail_opened": True,
        }
        controller.api("simulation", {"at": "2025-12-15 23:59:30", "running": False})
        day_end = controller.api("simulation", {"advance_seconds": 120}, timeout=90)
        assert day_end["start_at"] == "2025-12-15 23:59:30"
        assert day_end["period_start"] == "2025-12-15 00:00:00"
        assert day_end["simulated_at"].startswith("2025-12-15 23:59:59")
        assert day_end["period_finished"] and not day_end["running"]
        assert not controller.api("simulation", {"running": True})["running"]
        assert controller.api("snapshot", timeout=90)["throughput"] == day_chart
        report["calendar_boundary"] = {
            key: day_end[key] for key in (
                "start_at", "period_start", "period_end", "playback_end",
                "simulated_at", "period_finished", "running",
            )
        }
        assert {str(p.relative_to(ROOT)): digest(p) for p in inputs} == hashes
        report["all_csv_archive_weights_unchanged"] = True
        report["source_hashes"] = hashes
        (output / "integration.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(
            "PASS: real server controls, real Tk rendering and immutable source hashes",
            flush=True,
        )
        if args.review:
            root.title("Driver AI — проверка 1.7")
            root.deiconify()
            print("READY: isolated panel for visual review; close its window to finish", flush=True)
            root.mainloop()
    finally:
        if panel and not panel.closed:
            panel.close()
        elif root and not panel:
            root.destroy()
        if controller.port_open():
            controller.stop()


if __name__ == "__main__":
    main()
