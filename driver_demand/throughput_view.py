"""Tk chart for a full day of CSV order events, without a plotting dependency."""

from __future__ import annotations

import math
import tkinter as tk
from tkinter import ttk

from .data import timestamp


BG = "#111824"
SURFACE = "#1b2636"
GRID = "#35445a"
TEXT = "#eef3fa"
MUTED = "#9dadc3"
STARTED = "#76b9ff"
COMPLETED = "#79dfa8"


def count(value):
    return "—" if value is None else f"{int(value):,}".replace(",", " ")


def moment(value):
    return str(value or "—").replace("T", " ")[:19]


class ThroughputView(ttk.Frame):
    def __init__(self, parent, show_details=None):
        super().__init__(parent)
        self.data = None
        self.buckets = []
        self.selected_index = None
        self.show_details = show_details
        self.plot = None
        self.live = True
        self.title = ttk.Label(
            self,
            text="Заказы за выбранный день · CSV",
            font=("Segoe UI Semibold", 17),
        )
        self.title.pack(anchor="w")
        self.period = ttk.Label(self, text="Ожидание данных", foreground=MUTED)
        self.period.pack(anchor="w", pady=(6, 10))
        summary = ttk.Frame(self)
        summary.pack(fill="x", pady=(0, 12))
        self.started = ttk.Label(
            summary,
            text="Начато: —",
            foreground=STARTED,
            font=("Segoe UI Semibold", 18),
        )
        self.started.pack(side="left", padx=(0, 32))
        self.completed = ttk.Label(
            summary,
            text="Успешно завершено: —",
            foreground=COMPLETED,
            font=("Segoe UI Semibold", 18),
        )
        self.completed.pack(side="left")
        self.carried = ttk.Label(self, text="", foreground=MUTED)
        self.carried.pack(anchor="w", pady=(0, 8))
        legend = ttk.Frame(self)
        legend.pack(fill="x", pady=(0, 8))
        ttk.Label(legend, text="■  Начаты", foreground=STARTED).pack(
            side="left", padx=(0, 24)
        )
        ttk.Label(legend, text="■  Успешно завершены", foreground=COMPLETED).pack(
            side="left", padx=(0, 24)
        )
        ttk.Label(
            legend, text="Число заказов в каждом интервале", foreground=MUTED
        ).pack(side="left")
        self.canvas = tk.Canvas(self, bg=SURFACE, highlightthickness=0, height=350)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda event: self.draw())
        self.canvas.bind("<Motion>", self.hover)
        self.canvas.bind("<Leave>", lambda event: self.canvas.delete("tooltip"))
        self.canvas.bind("<Button-1>", self.select)
        self.canvas.bind("<Double-1>", self.detail)
        self.selection = ttk.Label(
            self,
            text="Наведите на столбец; нажмите, чтобы закрепить интервал.",
            foreground=MUTED,
            wraplength=1000,
        )
        self.selection.pack(anchor="w", fill="x", pady=(10, 4))
        footer = ttk.Frame(self)
        footer.pack(fill="x")
        self.warning = ttk.Label(footer, text="", foreground=MUTED, wraplength=900)
        self.warning.pack(side="left", fill="x", expand=True)
        self.detail_button = ttk.Button(
            footer, text="Данные интервала", command=self.detail, state="disabled"
        )
        self.detail_button.pack(side="right", padx=(12, 0))
        footer.bind(
            "<Configure>",
            lambda event: self.warning.configure(
                wraplength=max(200, event.width - 200)
            ),
        )
        self.bind(
            "<Configure>",
            lambda event: self.selection.configure(
                wraplength=max(200, event.width - 10)
            ),
        )

    def set_data(self, data):
        selected = (
            self.buckets[self.selected_index]
            if self.selected_index is not None
            and self.selected_index < len(self.buckets)
            else None
        )
        self.data = data
        self.buckets = list((data or {}).get("buckets", []))
        self.selected_index = next(
            (
                index
                for index, row in enumerate(self.buckets)
                if selected is not None
                and row.get("start_at") == selected.get("start_at")
                and row.get("end_at") == selected.get("end_at")
            ),
            None,
        )
        totals = (data or {}).get("totals", {})
        self.started.configure(text="Начато: " + count(totals.get("started")))
        self.completed.configure(
            text="Успешно завершено: " + count(totals.get("completed"))
        )
        self.carried.configure(
            text=(
                "В пути на начало дня: "
                + count(data.get("carried_in", 0))
                + " · приняты раньше, могут завершиться в этот день"
                if data
                else ""
            )
        )
        self._caption()
        self.draw()
        self._selection()

    def set_live(self, live):
        self.live = live
        self._caption()

    def _caption(self):
        if not self.data:
            self.period.configure(
                text="Данные графика появятся после подключения к обновлённому серверу"
            )
            self.warning.configure(text="")
            return
        step = self.data.get("interval_seconds")
        interval = ""
        if isinstance(step, (float, int)):
            interval = (
                f" · интервал {step / 60:g} мин"
                if step >= 60 and step % 60 == 0
                else f" · интервал {step:g} с"
            )
        state = "" if self.live else " · последняя полученная сводка"
        start = self.data.get("start_at")
        try:
            day = timestamp(start).strftime("%d.%m.%Y")
        except (ValueError, TypeError):
            day = str(start or "—")[:10]
        self.period.configure(
            text=f"{day} · 00:00:00–23:59:59 · Якутск{interval}{state}"
        )
        warnings = [
            "Весь выбранный день показан сразу по времени принятия и успешного завершения заказов из CSV. "
            "Ход симуляции и действия водителей приложения не меняют этот график."
        ]
        warnings.extend(self.data.get("warnings") or [])
        self.warning.configure(
            text="\n".join(dict.fromkeys(str(value) for value in warnings))
        )

    @staticmethod
    def _tick(value, with_date=False):
        try:
            at = timestamp(value)
            return at.strftime("%d.%m\n%H:%M") if with_date else at.strftime("%H:%M:%S")
        except (ValueError, TypeError):
            return moment(value)

    @staticmethod
    def _ceiling(value):
        if value <= 5:
            return 5, 1
        raw = value / 5
        unit = 10 ** math.floor(math.log10(raw))
        step = next(factor * unit for factor in (1, 2, 5, 10) if factor * unit >= raw)
        step = max(1, int(step))
        return int(math.ceil(value / step) * step), step

    def draw(self):
        canvas = self.canvas
        canvas.delete("all")
        width, height = max(canvas.winfo_width(), 400), max(canvas.winfo_height(), 200)
        left, top, right, bottom = 72, 35, width - 24, height - 70
        self.plot = (left, top, right, bottom)
        canvas.create_text(
            14, 16, text="Заказы", anchor="w", fill=MUTED, font=("Segoe UI", 10)
        )
        canvas.create_text(
            right,
            height - 16,
            text="Время по CSV · Якутск",
            anchor="e",
            fill=MUTED,
            font=("Segoe UI", 10),
        )
        if not self.buckets:
            canvas.create_text(
                width / 2,
                height / 2,
                text=(
                    "В выбранном дне нет данных CSV"
                    if self.data
                    else "Ожидание данных графика"
                ),
                fill=MUTED,
                font=("Segoe UI", 13),
            )
            return
        highest = max(
            max(float(row.get("started", 0)), float(row.get("completed", 0)))
            for row in self.buckets
        )
        ceiling, step = self._ceiling(highest)
        for value in range(0, ceiling + 1, step):
            y = bottom - value / ceiling * (bottom - top)
            canvas.create_line(left, y, right, y, fill=GRID)
            canvas.create_text(
                left - 10,
                y,
                text=count(value),
                fill=MUTED,
                anchor="e",
                font=("Segoe UI", 10),
            )
        cell = (right - left) / len(self.buckets)
        for index, row in enumerate(self.buckets):
            x = left + index * cell
            if index == self.selected_index:
                canvas.create_rectangle(
                    x, top, x + cell, bottom, fill="#263d54", outline=""
                )
            gutter = max(0.5, min(3, cell * 0.1))
            bar = (cell - gutter * 3) / 2
            for offset, key, color in (
                (0, "started", STARTED),
                (1, "completed", COMPLETED),
            ):
                value = max(0, float(row.get(key, 0)))
                if value:
                    x1 = x + gutter + offset * (bar + gutter)
                    y = bottom - value / ceiling * (bottom - top)
                    canvas.create_rectangle(
                        x1, y, x1 + max(0.5, bar), bottom, fill=color, outline=""
                    )
                    if cell >= 70:
                        canvas.create_text(
                            x1 + bar / 2,
                            y - 9,
                            text=count(value),
                            fill=color,
                            font=("Segoe UI", 9),
                        )
        canvas.create_line(left, top, left, bottom, right, bottom, fill=MUTED)
        for index, label in enumerate(
            ("00:00", "06:00", "12:00", "18:00", "24:00")
        ):
            x = left + index / 4 * (right - left)
            canvas.create_text(
                x,
                bottom + 13,
                text=label,
                anchor="nw" if index == 0 else "ne" if index == 4 else "n",
                fill=MUTED,
                font=("Segoe UI", 9),
            )

    def _index(self, event):
        if not self.buckets or not self.plot:
            return None
        left, top, right, bottom = self.plot
        if not (left <= event.x <= right and top <= event.y <= bottom):
            return None
        return min(
            len(self.buckets) - 1,
            int((event.x - left) / (right - left) * len(self.buckets)),
        )

    def _description(self, row):
        return (
            f"{moment(row.get('start_at'))} — {moment(row.get('end_at'))}\n"
            f"Начато: {count(row.get('started'))} · успешно завершено: {count(row.get('completed'))}\n"
            f"С начала дня: {count(row.get('cumulative_started'))} начато / {count(row.get('cumulative_completed'))} завершено"
        )

    def hover(self, event):
        self.canvas.delete("tooltip")
        index = self._index(event)
        if index is None:
            return
        width = min(430, max(250, self.canvas.winfo_width() - 20))
        x = min(max(10, event.x + 14), self.canvas.winfo_width() - width - 10)
        y = min(event.y + 16, max(10, self.canvas.winfo_height() - 100))
        item = self.canvas.create_text(
            x + 10,
            y + 8,
            text=self._description(self.buckets[index]),
            width=width - 20,
            anchor="nw",
            fill=TEXT,
            font=("Segoe UI", 10),
            tags="tooltip",
        )
        bounds = self.canvas.bbox(item)
        backdrop = self.canvas.create_rectangle(
            x, y, x + width, bounds[3] + 8, fill=BG, outline=MUTED, tags="tooltip"
        )
        self.canvas.tag_lower(backdrop, item)

    def select(self, event):
        index = self._index(event)
        if index is not None:
            self.selected_index = index
            self.draw()
            self._selection()

    def _selection(self):
        valid = self.selected_index is not None and self.selected_index < len(
            self.buckets
        )
        self.selection.configure(
            text=(
                self._description(self.buckets[self.selected_index])
                if valid
                else "Наведите на столбец; нажмите, чтобы закрепить интервал."
            )
        )
        self.detail_button.configure(state="normal" if valid else "disabled")

    def detail(self, event=None):
        if event is not None:
            self.select(event)
        if self.show_details and self.selected_index is not None:
            row = self.buckets[self.selected_index]
            self.show_details("Интервал графика", row)
