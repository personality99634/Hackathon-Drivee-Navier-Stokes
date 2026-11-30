"""Interactive Tk map of relative zone centres and the current replay snapshot."""

from __future__ import annotations

import json
import math
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont
from xml.etree import ElementTree as ET

from .city_map import map_routes, zone_key

BG = "#111824"
SURFACE = "#1b2636"
TEXT = "#eef3fa"
MUTED = "#9dadc3"
BLUE = "#76b9ff"
GREEN = "#79dfa8"
GOLD = "#ffc879"
PURPLE = "#c4a0ff"


class CityMapView(ttk.Frame):
    def __init__(self, parent, output_dir):
        super().__init__(parent)
        self.output_dir = Path(output_dir)
        self.layout = None
        self.snapshot = None
        self.live = False
        self.points = {}
        self.projected = {}
        self.selected = None
        self.route_key = None
        self.routes = []
        self.zoom = 1.0
        self.pan = [0.0, 0.0]
        self.drag = None
        self.moved = False
        self.zone = tk.StringVar()
        self.show_trips = tk.BooleanVar(value=False)
        self.show_links = tk.BooleanVar(value=False)
        bar = ttk.Frame(self)
        bar.pack(fill="x")
        self.clock = ttk.Label(
            bar, text="КАРТА ГОРОДА  ·  ожидание сводки", font=("Segoe UI Semibold", 12)
        )
        self.clock.pack(side="left")
        ttk.Button(bar, text="Сохранить карту", command=self.export).pack(side="right")
        self.subtitle = ttk.Label(
            self,
            text="Схема по расстояниям CSV · ориентация условная · границы районов неизвестны",
            foreground=MUTED,
            wraplength=1100,
        )
        self.subtitle.pack(anchor="w", pady=(6, 10))
        controls = ttk.Frame(self)
        controls.pack(fill="x", pady=(0, 10))
        ttk.Label(controls, text="Район").pack(side="left", padx=(0, 8))
        self.picker = ttk.Combobox(
            controls, textvariable=self.zone, state="readonly", width=5
        )
        self.picker.pack(side="left")
        self.picker.bind(
            "<<ComboboxSelected>>",
            lambda e: self.select_zone(self.zone.get(), center=True),
        )
        ttk.Button(controls, text="−", width=3, command=lambda: self.scale(0.8)).pack(
            side="left", padx=(12, 4)
        )
        ttk.Button(controls, text="+", width=3, command=lambda: self.scale(1.25)).pack(
            side="left"
        )
        ttk.Button(controls, text="Весь город", command=self.fit).pack(
            side="left", padx=8
        )
        ttk.Checkbutton(
            controls, text="Поездки", variable=self.show_trips, command=self.draw
        ).pack(side="left", padx=6)
        ttk.Checkbutton(
            controls, text="Ближние связи", variable=self.show_links, command=self.draw
        ).pack(side="left", padx=6)
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(
            body,
            bg="#131e2c",
            highlightthickness=1,
            highlightbackground="#2c3c51",
            cursor="hand2",
            takefocus=True,
        )
        self.canvas.pack(side="left", fill="both", expand=True)
        sidebar = ttk.Frame(body, width=304, padding=(14, 0, 0))
        sidebar.pack(side="right", fill="y")
        sidebar.pack_propagate(False)
        self.side_canvas = tk.Canvas(sidebar, bg=BG, highlightthickness=0)
        sidebar_scroll = ttk.Scrollbar(sidebar, command=self.side_canvas.yview)
        self.side_canvas.configure(yscrollcommand=sidebar_scroll.set)
        sidebar_scroll.pack(side="right", fill="y")
        self.side_canvas.pack(side="left", fill="both", expand=True)
        side = ttk.Frame(self.side_canvas)
        side_window = self.side_canvas.create_window((0, 0), window=side, anchor="nw")
        self.side_canvas.bind(
            "<Configure>",
            lambda e: self.side_canvas.itemconfigure(side_window, width=e.width),
        )
        side.bind(
            "<Configure>",
            lambda e: self.side_canvas.configure(
                scrollregion=self.side_canvas.bbox("all")
            ),
        )
        self.heading = ttk.Label(
            side, text="Выберите район", font=("Segoe UI Semibold", 17)
        )
        self.heading.pack(anchor="w", pady=(0, 8))
        info_frame = ttk.Frame(side)
        info_frame.pack(fill="x")
        self.info = tk.Text(
            info_frame,
            height=9,
            bg=BG,
            fg=TEXT,
            relief="flat",
            wrap="word",
            font=("Segoe UI", 10),
            state="disabled",
            highlightthickness=0,
        )
        info_scroll = ttk.Scrollbar(info_frame, command=self.info.yview)
        self.info.configure(yscrollcommand=info_scroll.set)
        info_scroll.pack(side="right", fill="y")
        self.info.pack(side="left", fill="x", expand=True)
        ttk.Label(side, text="Связанные заказы и поездки", foreground=MUTED).pack(
            anchor="w", pady=(14, 6)
        )
        tree_frame = ttk.Frame(side)
        tree_frame.pack(fill="both", expand=True)
        self.table = ttk.Treeview(
            tree_frame,
            columns=("state", "order", "route"),
            show="headings",
            selectmode="browse",
            height=5,
        )
        for key, title, width in [
            ("state", "Состояние", 102),
            ("order", "Заказ", 75),
            ("route", "А → Б", 70),
        ]:
            self.table.heading(key, text=title)
            self.table.column(key, width=width, minwidth=45, stretch=True)
        tree_scroll = ttk.Scrollbar(tree_frame, command=self.table.yview)
        self.table.configure(yscrollcommand=tree_scroll.set)
        self.table.pack(side="left", fill="both", expand=True)
        tree_scroll.pack(side="right", fill="y")
        self.table.bind("<<TreeviewSelect>>", self._route_selected)
        self.route_text = ttk.Label(
            side,
            text="Выберите строку, чтобы увидеть А → Б.",
            wraplength=272,
            foreground=MUTED,
        )
        self.route_text.pack(anchor="w", fill="x", pady=(10, 0))
        legend = ttk.Frame(self)
        legend.pack(fill="x", pady=(10, 0))
        ttk.Label(legend, text="Заказы:", foreground=MUTED).pack(
            side="left", padx=(0, 10)
        )
        for count, label in [(0, "0"), (1, "1"), (2, "2–4"), (5, "5+")]:
            tk.Label(
                legend,
                text="● " + label,
                fg=MUTED if not count else self.color(count),
                bg=BG,
            ).pack(side="left", padx=(0, 10))
        ttk.Label(
            legend, text="Ободок: клиенты · связи: CSV / клиент", foreground=MUTED
        ).pack(side="left", padx=(8, 0))
        self.hint = ttk.Label(
            self,
            text="Колесо — масштаб · перетаскивание — сдвиг · клик — район",
            foreground=MUTED,
            wraplength=1100,
        )
        self.hint.pack(anchor="w", pady=(4, 0))
        self.canvas.bind("<Configure>", lambda e: self.draw())
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._move)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<Motion>", self._hover)
        self.canvas.bind("<Leave>", lambda e: self.canvas.delete("tooltip"))
        self.canvas.bind("<Key-plus>", lambda e: self.scale(1.25))
        self.canvas.bind("<Key-minus>", lambda e: self.scale(0.8))
        self.canvas.bind("<Key-Home>", lambda e: self.fit())
        self.side_canvas.bind(
            "<MouseWheel>",
            lambda e: self.side_canvas.yview_scroll(-int(e.delta / 120), "units"),
        )
        self._set_info(
            "Центры районов восстановлены из расстояний. Это условная схема города, без улиц и географической привязки."
        )

    def set_layout(self, layout, error=None):
        if error:
            self.layout = None
            self.points = {}
            self.projected = {}
            self.picker.configure(values=())
            self.heading.configure(text="Карта недоступна")
            self._set_info(error)
            self.table.delete(*self.table.get_children())
            self.route_key = None
            self.route_text.configure(text="")
            self.subtitle.configure(text="Карта недоступна: " + error)
            self.draw()
            return
        changed = (
            not self.layout
            or self.layout["distance_sha256"] != layout["distance_sha256"]
        )
        self.layout = layout
        self.points = {z["zone"]: (z["x_km"], z["y_km"]) for z in layout["zones"]}
        self.picker.configure(values=tuple(self.points))
        quality = layout["quality"]
        self.subtitle.configure(
            text=f"Схема {len(self.points)} районов по CSV · ориентация условная · средняя ошибка расстояния {quality['mean_error_m']:.1f} м"
        )
        if quality["normalized_stress"] > 0.1:
            self.subtitle.configure(
                text=self.subtitle.cget("text") + " · высокая погрешность проекции"
            )
        if changed:
            self.selected = (
                self.selected
                if self.selected in self.points
                else next(iter(self.points))
            )
            self.zone.set(self.selected)
            self.fit()
        self._details()
        self.draw()

    def set_snapshot(self, snapshot, live=True):
        self.snapshot, self.live = snapshot, live
        self.routes = map_routes(snapshot) if snapshot else []
        if self.route_key not in {r["key"] for r in self.routes}:
            self.route_key = None
        if snapshot:
            sim = snapshot["simulation"]
            state = (
                ("Воспроизведение" if sim["running"] else "Пауза")
                if live
                else "Последняя сводка · нет связи"
            )
            self.clock.configure(text=f"{str(sim['simulated_at'])[:19]}  ·  {state}")
            limits = snapshot.get("limits", {})
            self.hint.configure(
                text="Колесо — масштаб · клик — район. Счётчики: весь город; строки заказов/поездок: "
                f"до {limits.get('orders', 500)}/{limits.get('archive_active_trips', 500)}. Положение машин между событиями неизвестно."
            )
        else:
            self.clock.configure(text="КАРТА ГОРОДА · сервер выключен, событий нет")
        self._details()
        self.draw()

    def _counts(self):
        return {
            str(z["zone"]): z["open_orders"]
            for z in (self.snapshot or {}).get("zones", [])
        }

    def _clients(self, zone):
        return [
            c
            for c in (self.snapshot or {}).get("clients", [])
            if str(c.get("zone")) == zone
        ]

    @staticmethod
    def color(count):
        return (
            "#26374b"
            if count == 0
            else BLUE if count == 1 else GREEN if count < 5 else GOLD
        )

    def transform(self):
        width, height = max(self.canvas.winfo_width(), 100), max(
            self.canvas.winfo_height(), 100
        )
        xs, ys = zip(*self.points.values())
        unit = (
            min(
                max(width - 100, 20) / max(max(xs) - min(xs), 1),
                max(height - 100, 20) / max(max(ys) - min(ys), 1),
            )
            * self.zoom
        )
        return (
            unit,
            width / 2 + self.pan[0],
            height / 2 + self.pan[1],
            (max(xs) + min(xs)) / 2,
            (max(ys) + min(ys)) / 2,
        )

    def draw(self):
        c = self.canvas
        c.delete("all")
        if not self.points:
            c.create_text(
                max(c.winfo_width(), 300) / 2,
                max(c.winfo_height(), 180) / 2,
                fill=MUTED,
                text=(
                    "Ожидание таблицы расстояний…"
                    if not self.layout
                    else "Нет координат"
                ),
                font=("Segoe UI", 12),
            )
            return
        unit, ox, oy, cx, cy = self.transform()
        self.projected = {
            z: (ox + (x - cx) * unit, oy - (y - cy) * unit)
            for z, (x, y) in self.points.items()
        }
        w, h = c.winfo_width(), c.winfo_height()
        spacing = 5 * unit
        for x in range(int((ox - cx * unit) % spacing), w, max(1, round(spacing))):
            c.create_line(x, 0, x, h, fill="#1c2b3d", tags="grid")
        for y in range(int((oy + cy * unit) % spacing), h, max(1, round(spacing))):
            c.create_line(0, y, w, y, fill="#1c2b3d", tags="grid")
        if self.show_links.get() and self.selected:
            for zone, _ in self.neighbors(self.selected):
                self._link(self.selected, zone, "#526b86", dash=(4, 5), width=1)
        if self.show_trips.get():
            pairs = {
                (str(r["from_zone"]), str(r["to_zone"]), r["kind"])
                for r in self.routes
                if r["kind"] != "order"
            }
            for a, b, kind in sorted(pairs):
                self._link(a, b, "#425f58" if kind == "client" else "#4b435e", width=1)
        route = next((r for r in self.routes if r["key"] == self.route_key), None)
        if route:
            self._link(
                str(route["from_zone"]),
                str(route["to_zone"]),
                GREEN if route["kind"] == "client" else GOLD,
                width=3,
            )
        counts = self._counts()
        # Selected centre is drawn last so clustered points remain selectable.
        for zone in sorted(
            self.points, key=lambda z: (z == self.selected, zone_key(z))
        ):
            x, y = self.projected[zone]
            if not (-35 < x < w + 35 and -35 < y < h + 35):
                continue
            count = counts.get(zone, 0)
            radius = 12
            selected = zone == self.selected
            clients = self._clients(zone)
            if count:
                halo = min(26, 17 + count)
                c.create_oval(
                    x - halo,
                    y - halo,
                    x + halo,
                    y + halo,
                    fill="#243d43",
                    outline="",
                    tags="halo",
                )
            if clients or selected:
                c.create_oval(
                    x - 16,
                    y - 16,
                    x + 16,
                    y + 16,
                    outline=TEXT if selected else BLUE,
                    width=2,
                    tags="ring",
                )
            c.create_oval(
                x - radius,
                y - radius,
                x + radius,
                y + radius,
                fill=self.color(count),
                outline="#66829d" if not count else "",
                tags=("zone", "zone:" + zone),
            )
            c.create_text(
                x,
                y,
                text=zone,
                fill=BG if count else TEXT,
                font=("Segoe UI Semibold", 9),
                tags=("zone", "zone:" + zone),
            )
            if count:
                c.create_text(
                    x + 14,
                    y - 17,
                    text=str(count),
                    fill=GOLD,
                    font=("Segoe UI Semibold", 9),
                    tags="count",
                )
        if route:
            endpoints = [("А", str(route["from_zone"])), ("Б", str(route["to_zone"]))]
            if route["from_zone"] == route["to_zone"]:
                endpoints = [("А/Б", str(route["from_zone"]))]
            for endpoint, zone in endpoints:
                if zone in self.projected:
                    x, y = self.projected[zone]
                    c.create_text(
                        x + 22,
                        y,
                        text=endpoint,
                        anchor="w",
                        fill=GOLD,
                        font=("Segoe UI Semibold", 11),
                    )
        length = 5 if 5 * unit < w * 0.35 else 1
        c.create_rectangle(
            12, h - 48, 40 + length * unit, h - 10, fill="#131e2c", outline=""
        )
        c.create_line(24, h - 25, 24 + length * unit, h - 25, fill=MUTED, width=2)
        c.create_text(
            24,
            h - 39,
            anchor="w",
            text=f"{length} км · схема",
            fill=MUTED,
            font=("Segoe UI", 9),
        )
        c.create_rectangle(10, 10, 215, 40, fill="#131e2c", outline="")
        total = sum(counts.values()) if self.snapshot else "—"
        c.create_text(
            20,
            25,
            anchor="w",
            text=f"Открытых заказов: {total}",
            fill=TEXT,
            font=("Segoe UI Semibold", 10),
        )
        if not self.live:
            c.create_text(
                w - 16,
                h - 18,
                anchor="e",
                text="НЕТ ОБНОВЛЕНИЙ",
                fill=GOLD,
                font=("Segoe UI", 9),
            )

    def _link(self, a, b, color, **kwargs):
        if a not in self.projected or b not in self.projected:
            return
        x, y = self.projected[a]
        x2, y2 = self.projected[b]
        if a == b:
            self.canvas.create_line(
                x + 12,
                y - 8,
                x + 45,
                y - 25,
                x + 45,
                y + 25,
                x + 12,
                y + 8,
                smooth=True,
                arrow="last",
                fill=color,
                tags="route",
                **kwargs,
            )
        else:
            distance = math.hypot(x2 - x, y2 - y)
            if distance > 0.01:
                margin = min(17, distance * 0.2)
                dx, dy = (x2 - x) / distance * margin, (y2 - y) / distance * margin
                self.canvas.create_line(
                    x + dx,
                    y + dy,
                    x2 - dx,
                    y2 - dy,
                    arrow="last",
                    fill=color,
                    tags="route",
                    **kwargs,
                )

    def neighbors(self, zone):
        if not self.layout:
            return []
        return sorted(
            ((z, km) for z, km in self.layout["distances"][zone].items() if z != zone),
            key=lambda pair: (pair[1], zone_key(pair[0])),
        )[:4]

    def select_zone(self, zone, center=False):
        if zone not in self.points:
            return
        self.selected = zone
        self.zone.set(zone)
        self.route_key = None
        if center:
            unit, _, _, cx, cy = self.transform()
            x, y = self.points[zone]
            self.pan = [-(x - cx) * unit, (y - cy) * unit]
        self._details()
        self.draw()

    def _set_info(self, text):
        self.info.configure(state="normal")
        self.info.delete("1.0", "end")
        self.info.insert("1.0", text)
        self.info.configure(state="disabled")

    def _details(self):
        zone = self.selected
        if not zone or zone not in self.points:
            return
        self.heading.configure(text="Район " + zone)
        count = self._counts().get(zone, 0) if self.snapshot else "нет сводки"
        clients = self._clients(zone)
        text = f"Открытых заказов: {count}\nКлиентов с этим районом: {len(clients)}"
        if clients:
            text += "\n" + ", ".join(
                str(c["driver_id"])
                + (" (в поездке)" if c.get("status") == "on_trip" else "")
                for c in clients
            )
            text += "\nРайон клиента — последнее состояние, не GPS."
        text += "\n\nБлижайшие центры по CSV:\n" + "\n".join(
            f"Район {z} · {km:g} км" for z, km in self.neighbors(zone)
        )
        self._set_info(text)
        rows = [
            r
            for r in self.routes
            if str(r["from_zone"]) == zone or str(r["to_zone"]) == zone
        ]
        desired = {r["key"] for r in rows}
        for key in self.table.get_children():
            if key not in desired:
                self.table.delete(key)
        for i, row in enumerate(rows):
            values = (
                row["label"],
                row["order_id"],
                f"{row['from_zone']} → {row['to_zone']}",
            )
            if self.table.exists(row["key"]):
                self.table.item(row["key"], values=values)
                self.table.move(row["key"], "", i)
            else:
                self.table.insert("", "end", iid=row["key"], values=values)
        if self.route_key in desired:
            self.table.selection_set(self.route_key)
        else:
            self.route_key = None
            self.table.selection_remove(*self.table.selection())
        self._route_description()

    def _route_selected(self, event=None):
        selected = self.table.selection()
        self.route_key = selected[0] if selected else None
        self._route_description()
        self.draw()

    def _route_description(self):
        row = next((r for r in self.routes if r["key"] == self.route_key), None)
        if not row:
            self.route_text.configure(
                text="Выберите строку: связь А → Б, без дорожного маршрута. Границы и площадь районов неизвестны."
            )
            return
        a, b = str(row["from_zone"]), str(row["to_zone"])
        km = self.layout["distances"].get(a, {}).get(b) if self.layout else None
        text = f"Заказ {row['order_id']} · {a} → {b}\n"
        text += (
            f"Между центрами: {km:g} км\n"
            if km is not None
            else "Расстояние между центрами неизвестно\n"
        )
        if row.get("trip_distance_m") is not None:
            text += f"Поездка по CSV: {row['trip_distance_m']/1000:g} км\n"
        if row.get("driver_id") or row.get("assigned_driver_id"):
            text += (
                "Водитель: "
                + str(row.get("assigned_driver_id") or row["driver_id"])
                + "\n"
            )
        text += "Линия связывает районы. Положение автомобиля неизвестно."
        self.route_text.configure(text=text)

    def fit(self):
        self.zoom, self.pan = 1.0, [0.0, 0.0]
        self.draw()

    def scale(self, factor, x=None, y=None):
        old = self.zoom
        self.zoom = max(0.65, min(12.0, old * factor))
        ratio = self.zoom / old
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        x = width / 2 if x is None else x
        y = height / 2 if y is None else y
        self.pan = [
            (self.pan[0] + width / 2 - x) * ratio + x - width / 2,
            (self.pan[1] + height / 2 - y) * ratio + y - height / 2,
        ]
        self.draw()

    def _wheel(self, event):
        self.scale(1.2 if event.delta > 0 else 1 / 1.2, event.x, event.y)
        return "break"

    def _press(self, event):
        self.canvas.focus_set()
        self.drag = (event.x, event.y, *self.pan)
        self.moved = False

    def _move(self, event):
        if self.drag:
            x, y, px, py = self.drag
            self.moved = self.moved or abs(event.x - x) + abs(event.y - y) > 5
            self.pan = [px + event.x - x, py + event.y - y]
            self.draw()

    def _nearest(self, x, y):
        candidates = [
            (math.hypot(x - px, y - py), z) for z, (px, py) in self.projected.items()
        ]
        distance, zone = min(candidates, default=(float("inf"), None))
        return zone if distance <= 19 else None

    def _release(self, event):
        if not self.moved:
            zone = self._nearest(event.x, event.y)
            if zone:
                self.select_zone(zone)
        self.drag = None

    def _hover(self, event):
        self.canvas.delete("tooltip")
        zone = self._nearest(event.x, event.y)
        if zone:
            count = self._counts().get(zone, 0) if self.snapshot else "—"
            text = f"Район {zone}  ·  открыто {count}  ·  клиентов {len(self._clients(zone))}"
            width = min(300, self.canvas.winfo_width() - 20)
            x, y = min(event.x + 15, self.canvas.winfo_width() - width - 8), min(
                event.y + 22, self.canvas.winfo_height() - 42
            )
            self.canvas.create_rectangle(
                x - 8,
                y - 8,
                x + width,
                y + 28,
                fill=SURFACE,
                outline=BLUE,
                tags="tooltip",
            )
            self.canvas.create_text(
                x,
                y,
                anchor="nw",
                text=text,
                width=width,
                fill=TEXT,
                font=("Segoe UI", 10),
                tags="tooltip",
            )

    def export(self):
        if not self.layout:
            messagebox.showinfo(
                "Нет карты", "Дождитесь загрузки расстояний.", parent=self
            )
            return
        self.output_dir.mkdir(parents=True, exist_ok=True)
        target = filedialog.asksaveasfilename(
            parent=self,
            initialdir=self.output_dir,
            initialfile="city-map.svg",
            defaultextension=".svg",
            filetypes=[("Изображение SVG", "*.svg"), ("Карта и сводка JSON", "*.json")],
        )
        if target:
            try:
                if Path(target).suffix.lower() == ".svg":
                    self.write_svg(target)
                else:
                    Path(target).write_text(
                        json.dumps(
                            {
                                "layout": self.layout,
                                "snapshot": self.snapshot,
                                "live_at_export": self.live,
                            },
                            ensure_ascii=False,
                            indent=2,
                        ),
                        encoding="utf-8",
                    )
            except OSError as exc:
                messagebox.showerror("Не удалось сохранить", str(exc), parent=self)

    def write_svg(self, target):
        """Export the actual Canvas drawing, not a screenshot of the desktop."""
        c = self.canvas
        w, h = c.winfo_width(), c.winfo_height()
        doc = ET.Element(
            "svg",
            xmlns="http://www.w3.org/2000/svg",
            width=str(w),
            height=str(h + 106),
            viewBox=f"0 0 {w} {h+106}",
        )
        ET.SubElement(doc, "title").text = "Схема города по расстояниям CSV"
        ET.SubElement(doc, "desc").text = (
            self.subtitle.cget("text") + ". Без улиц, границ и GPS автомобилей."
        )
        ET.SubElement(doc, "rect", width=str(w), height=str(h + 106), fill=c.cget("bg"))
        for y, text in [
            (24, self.clock.cget("text")),
            (48, self.subtitle.cget("text")),
        ]:
            ET.SubElement(
                doc,
                "text",
                x="16",
                y=str(y),
                fill=TEXT if y == 24 else MUTED,
                attrib={"font-family": "Segoe UI, sans-serif", "font-size": "13"},
            ).text = text
        defs = ET.SubElement(doc, "defs")
        clip = ET.SubElement(defs, "clipPath", id="map")
        ET.SubElement(clip, "rect", width=str(w), height=str(h))
        group = ET.SubElement(
            doc, "g", transform="translate(0 64)", attrib={"clip-path": "url(#map)"}
        )
        for item in c.find_all():
            if "tooltip" in c.gettags(item):
                continue
            kind, coords = c.type(item), c.coords(item)
            fill = c.itemcget(item, "fill") or "none"
            if kind in {"oval", "rectangle"}:
                x, y, x2, y2 = coords
                attrs = {
                    "fill": fill,
                    "stroke": c.itemcget(item, "outline") or "none",
                    "stroke-width": c.itemcget(item, "width"),
                }
                if kind == "oval":
                    ET.SubElement(
                        group,
                        "ellipse",
                        cx=str((x + x2) / 2),
                        cy=str((y + y2) / 2),
                        rx=str((x2 - x) / 2),
                        ry=str((y2 - y) / 2),
                        attrib=attrs,
                    )
                else:
                    ET.SubElement(
                        group,
                        "rect",
                        x=str(x),
                        y=str(y),
                        width=str(x2 - x),
                        height=str(y2 - y),
                        attrib=attrs,
                    )
            elif kind == "line":
                attrs = {
                    "points": " ".join(
                        f"{coords[i]},{coords[i+1]}" for i in range(0, len(coords), 2)
                    ),
                    "fill": "none",
                    "stroke": fill,
                    "stroke-width": c.itemcget(item, "width"),
                }
                dash = c.itemcget(item, "dash")
                if dash:
                    attrs["stroke-dasharray"] = dash
                if c.itemcget(item, "arrow") != "none":
                    marker_id = "arrow" + str(item)
                    marker = ET.SubElement(
                        defs,
                        "marker",
                        id=marker_id,
                        markerWidth="6",
                        markerHeight="6",
                        refX="5",
                        refY="3",
                        orient="auto",
                    )
                    ET.SubElement(marker, "path", d="M 0 0 L 6 3 L 0 6 Z", fill=fill)
                    attrs["marker-end"] = f"url(#{marker_id})"
                ET.SubElement(group, "polyline", attrib=attrs)
            elif kind == "text":
                font = tkfont.Font(root=c, font=c.itemcget(item, "font"))
                anchor = c.itemcget(item, "anchor")
                attrs = {
                    "x": str(coords[0]),
                    "y": str(coords[1]),
                    "fill": fill,
                    "font-family": font.actual("family") + ", sans-serif",
                    "font-size": str(abs(font.actual("size")) * c.winfo_fpixels("1p")),
                    "font-weight": font.actual("weight"),
                    "text-anchor": (
                        "start"
                        if anchor in {"w", "nw", "sw"}
                        else "end" if anchor in {"e", "ne", "se"} else "middle"
                    ),
                    "dominant-baseline": "middle",
                }
                ET.SubElement(group, "text", attrib=attrs).text = c.itemcget(
                    item, "text"
                )
        ET.SubElement(
            doc,
            "text",
            x="16",
            y=str(h + 92),
            fill=MUTED,
            attrib={"font-family": "Segoe UI, sans-serif", "font-size": "12"},
        ).text = "Номер — район · число рядом — открытые заказы · синий ободок — район клиента · ориентация условная"
        ET.ElementTree(doc).write(target, encoding="utf-8", xml_declaration=True)
