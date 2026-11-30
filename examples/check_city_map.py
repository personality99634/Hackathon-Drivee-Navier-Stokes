"""Read-only live-map check using real Tk widgets and the actual archive."""

from pathlib import Path
import csv
import hashlib
import json
import sys
import tkinter as tk
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from driver_demand.city_map import build_layout
from driver_demand.server_control import ServerController
from driver_demand.server_panel import ServerPanel


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def main():
    out = ROOT / "runs/city-map"
    out.mkdir(parents=True, exist_ok=True)
    source_csv = ROOT / "data/raw/drivee_case_data/data/zone_distances.csv"
    before = digest(source_csv)
    root = tk.Tk()
    root.withdraw()
    panel = ServerPanel(root, ServerController())
    errors = []
    root.report_callback_exception = lambda typ, value, trace: errors.append(str(value))
    try:
        response = panel._refresh_data()
        panel._receive(response)
        assert panel.city_map.layout, response[-1]
        view = panel.city_map
        with source_csv.open(encoding="utf-8-sig") as stream:
            raw_layout = build_layout(list(csv.DictReader(stream)))
        assert view.layout["distance_sha256"] == raw_layout["distance_sha256"]
        assert len(view.points) == 57
        assert view.layout["quality"]["mean_error_m"] < 3
        panel.tabs.select(1)
        root.deiconify()
        results = []
        for width, height in [(1280, 880), (1040, 740)]:
            root.geometry(f"{width}x{height}")
            root.update()
            root.update_idletasks()
            view.fit()
            root.update_idletasks()
            assert len(view.projected) == 57
            for x, y in view.projected.values():
                assert 0 < x < view.canvas.winfo_width(), (
                    width,
                    height,
                    x,
                    y,
                    view.canvas.winfo_width(),
                    view.canvas.winfo_height(),
                )
                assert 0 < y < view.canvas.winfo_height(), (
                    width,
                    height,
                    x,
                    y,
                    view.canvas.winfo_width(),
                    view.canvas.winfo_height(),
                )
            assert (
                view.canvas.winfo_width() >= 500 and view.canvas.winfo_height() >= 200
            )
            for widget in (view.canvas, view.picker, view.hint):
                x, y = (
                    widget.winfo_rootx() - root.winfo_rootx(),
                    widget.winfo_rooty() - root.winfo_rooty(),
                )
                assert (
                    x >= 0
                    and y >= 0
                    and x + widget.winfo_width() <= width
                    and y + widget.winfo_height() <= height
                )
            view.side_canvas.yview_moveto(1)
            root.update_idletasks()
            assert (
                view.route_text.winfo_rooty() + view.route_text.winfo_height()
                <= view.side_canvas.winfo_rooty() + view.side_canvas.winfo_height() + 2
            )
            results.append(
                {
                    "window": [width, height],
                    "canvas": [view.canvas.winfo_width(), view.canvas.winfo_height()],
                    "all_centres_in_view": True,
                    "sidebar_scrollable": True,
                }
            )
        root.geometry("1280x880")
        root.update()
        root.update_idletasks()
        view.fit()
        # The point under the wheel remains fixed while zooming.
        x, y = view.projected["1"]
        view.scale(2, x, y)
        assert (
            abs(view.projected["1"][0] - x) < 1e-7
            and abs(view.projected["1"][1] - y) < 1e-7
        )
        view.select_zone("1", center=True)
        assert abs(view.projected["1"][0] - view.canvas.winfo_width() / 2) < 1e-7
        view.fit()
        if view.routes:
            route = view.routes[0]
            view.select_zone(str(route["from_zone"]))
            view.table.selection_set(route["key"])
            view._route_selected()
            assert view.route_key == route["key"]
            assert len(view.canvas.find_withtag("route")) > 0
        view.show_links.set(True)
        view.draw()
        assert len(view.canvas.find_withtag("route")) >= 4
        view.write_svg(out / "city-map.svg")
        view.show_links.set(False)
        snapshot = view.snapshot
        view.set_snapshot(snapshot, live=False)
        assert not view.live
        assert "НЕТ ОБНОВЛЕНИЙ" in [
            view.canvas.itemcget(i, "text")
            for i in view.canvas.find_all()
            if view.canvas.type(i) == "text"
        ]
        view.set_snapshot(snapshot, live=True)
        (out / "layout.json").write_text(
            json.dumps(view.layout, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out / "snapshot.json").write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        report = {
            "quality": view.layout["quality"],
            "sizes": results,
            "zoom_anchor_verified": True,
            "stale_state_verified": True,
            "source_csv_unchanged": digest(source_csv) == before,
            "live_state": response[0]["state"],
            "tk_callback_errors": errors,
            "native_screenshot_review": "unavailable: Computer Use kernel assets error",
        }
        assert report["source_csv_unchanged"] and not errors
        (out / "checks.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(report, ensure_ascii=False))
    finally:
        panel.close()


if __name__ == "__main__":
    main()
