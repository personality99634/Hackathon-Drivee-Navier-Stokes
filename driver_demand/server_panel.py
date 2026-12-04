"""Windows operator window; remains usable when the model server is stopped."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
from pathlib import Path
import queue
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import webbrowser
from urllib.parse import quote

from .server_control import ServerController
from .city_map import archive_for_demo, load_layout
from .city_map_view import CityMapView
from .throughput_view import ThroughputView
from .trip_log_view import TripLogWindow, log_path
from .recorded_panel import RecordedPanel


BG = "#111824"
SURFACE = "#46505E"
RAISED = "#46505E"
TEXT = "#eef3fa"
MUTED = "#9dadc3"
ACCENT = "#9CEB27"
BLUE = "#40BEF6"
RED = "#ff8b9a"
SCENARIOS = {"recorded": "Запись CSV", "city": "Город"}
STATUS = {
    "available": "Свободен",
    "on_trip": "В поездке",
    "offline": "Не на линии",
    "break": "Перерыв",
    "open": "Открыт",
    "accepted": "Принят",
    "completed": "Завершён",
    "idle": "Ожидает",
    "unknown": "Нет данных",
    "queued": "Следующий заказ",
}
EVENT = {
    "order_created": "Создан заказ",
    "bid_submitted": "Предложена цена",
    "order_accepted": "Принят по CSV",
    "order_completed": "Завершён по CSV",
    "order_claimed": "Принят водителем приложения",
    "claim_completed": "Завершён водителем приложения",
    "claim_queued": "Зарезервирован следующий заказ",
    "queued_started": "Начат следующий заказ",
}


def number(value):
    return "Нет данных" if value is None else f"{value:,.0f}".replace(",", " ")


def money(value):
    if value is None:
        return "—"
    return f"{value:,.2f}".rstrip("0").rstrip(".").replace(",", " ") + " ₽"


def stamp(value):
    return str(value or "—").replace("T", " ")[:19]


def elapsed(value):
    if value is None:
        return "Нет данных"
    seconds = max(0, int(value))
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours} ч {minutes:02} мин" if hours else f"{minutes} мин {seconds:02} с"


SOURCE = {"app": "Приложение", "archive": "Архив CSV", "csv": "Архив CSV"}
FIELDS = {
    "order_id": "Заказ",
    "driver_id": "Водитель",
    "passenger_id": "Пассажир",
    "from_zone": "Район подачи А",
    "to_zone": "Район высадки Б",
    "status": "Состояние",
    "source": "Источник",
    "zone": "Последний известный район",
    "passenger_price": "Цена пассажира, ₽",
    "offered_price": "Принятая цена, ₽",
    "recommended_price": "Рекомендация CSV, ₽",
    "ai_recommended_price": "AI-ставка, ₽",
    "trip_distance_m": "Расстояние поездки, м",
    "trip_duration_s": "Длительность поездки, с",
    "created_ts": "Появление заказа",
    "archive_accept_ts": "Принятие по архиву",
    "archive_done_ts": "Завершение по архиву",
    "waiting_seconds": "Ожидание, с",
    "waiting_since": "Начало ожидания",
    "evidence_at": "Время наблюдения",
    "next_archive_event_at": "Следующее событие архива",
    "shift_start": "Начало смены",
    "shift_end": "Конец смены",
    "zone_is_last_observation": "Район взят из последнего наблюдения",
    "completed_in_run": "Завершено за период прогона",
    "revenue_in_run": "Выручка за период, ₽",
    "profile": "Параметры водителя",
    "notifications_enabled": "Уведомления включены",
    "seconds_since_request": "Секунд после запроса приложения",
    "start_at": "Начало интервала",
    "end_at": "Конец интервала",
    "started": "Начатые заказы",
    "completed": "Успешно завершённые заказы",
    "cumulative_started": "Начато с начала периода",
    "cumulative_completed": "Завершено с начала периода",
    "claimed_ts": "Принятие водителем приложения",
    "replay_done_ts": "Завершение в симуляции",
    "assigned_driver_id": "Назначенный водитель",
    "archive_driver_id": "Водитель в архиве",
    "pickup_m": "Подача, м",
    "pickup_s": "Подача, с",
    "accept_ts": "Начало поездки",
    "done_ts": "Завершение поездки",
    "bid_ts": "Время предложения цены",
    "bid_price": "Предложенная цена, ₽",
    "shift_id": "Смена",
    "started_ts": "Начало поездки",
    "outcome": "Результат ставки",
    "rides": "Поездок",
    "earnings": "Выручка, ₽",
}


class Table(ttk.Frame):
    def __init__(self, parent, columns, details=None, height=12):
        super().__init__(parent)
        self.columns = columns
        self.items = {}
        self.tree = ttk.Treeview(
            self,
            columns=[c[0] for c in columns],
            show="headings",
            height=height,
            selectmode="browse",
        )
        for key, title, width in columns:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=65, anchor="w", stretch=True)
        ybar = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        xbar = ttk.Scrollbar(self, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ybar.grid(row=0, column=1, sticky="ns")
        xbar.grid(row=1, column=0, sticky="ew")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        if details:
            self.tree.bind("<Double-1>", lambda event: details(self.selected()))
            self.tree.bind("<Return>", lambda event: details(self.selected()))

    def selected(self):
        selected = self.tree.selection()
        return self.items.get(selected[0]) if selected else None

    def update_rows(self, rows, key):
        selected = self.tree.selection()
        old_scroll = self.tree.yview()
        desired = set()
        for index, row in enumerate(rows):
            ident = str(key(row))
            desired.add(ident)
            values = tuple(row.get(c[0], "—") for c in self.columns)
            if self.tree.exists(ident):
                if tuple(map(str, self.tree.item(ident, "values"))) != tuple(
                    map(str, values)
                ):
                    self.tree.item(ident, values=values)
                self.tree.move(ident, "", index)
            else:
                self.tree.insert("", "end", iid=ident, values=values)
            self.items[ident] = row
        for ident in set(self.items) - desired:
            self.tree.delete(ident)
            del self.items[ident]
        if selected and selected[0] in desired:
            self.tree.selection_set(selected[0])
        if old_scroll:
            self.tree.yview_moveto(old_scroll[0])


class ServerPanel:
    def __init__(self, root, controller, *, scenario="recorded"):
        if scenario not in SCENARIOS:
            raise ValueError("Unknown panel scenario")
        self.root, self.controller = root, controller
        self.scenario = scenario
        self.recorded_state = {}
        self.city_state = {"state": "checking"}
        self.city_logs = ""
        self.executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="server-panel"
        )
        self.results = queue.Queue()
        self.busy = False
        self.closed = False
        self.snapshot = None
        self.server_state = "checking"
        self.action_buttons = []
        self.metric_labels = {}
        self.map_cache_key = None
        self.map_cache = None
        root.title("Driver AI — управление сервером")
        screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(f"{min(1280, screen_w-80)}x{min(880, screen_h-100)}")
        root.minsize(min(1040, screen_w - 80), min(740, screen_h - 100))
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._style()
        self._build()
        root.after(100, self._drain)
        root.after(250, self.refresh)
        root.after(5000, self._poll)

    def _style(self):
        self.root.option_add("*Font", ("Segoe UI", 10))
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", background=BG, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=SURFACE)
        style.configure("TLabel", background=BG, foreground=TEXT)
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Title.TLabel", font=("Segoe UI Semibold", 23))
        style.configure(
            "TButton",
            background=RAISED,
            foreground=TEXT,
            borderwidth=0,
            padding=(13, 9),
        )
        style.map(
            "TButton",
            background=[("disabled", BG), ("active", "#536171")],
            foreground=[("disabled", "#66758b")],
        )
        style.configure("Accent.TButton", background=ACCENT, foreground=BG)
        style.map(
            "Accent.TButton",
            background=[("disabled", BG), ("active", ACCENT)],
        )
        style.configure(
            "TEntry",
            fieldbackground=SURFACE,
            foreground=TEXT,
            padding=7,
            insertcolor=TEXT,
        )
        style.configure(
            "TCombobox",
            fieldbackground=SURFACE,
            background=RAISED,
            foreground=TEXT,
            padding=6,
            arrowcolor=TEXT,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", SURFACE)],
            foreground=[("readonly", TEXT)],
        )
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure(
            "TNotebook.Tab", background=BG, foreground=MUTED, padding=(17, 11)
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", SURFACE)],
            foreground=[("selected", TEXT)],
        )
        style.configure(
            "Treeview",
            background=SURFACE,
            fieldbackground=SURFACE,
            foreground=TEXT,
            rowheight=34,
            borderwidth=0,
        )
        style.configure(
            "Treeview.Heading",
            background=RAISED,
            foreground=MUTED,
            padding=(8, 9),
            relief="flat",
        )
        style.map(
            "Treeview",
            background=[("selected", BLUE)],
            foreground=[("selected", BG)],
        )
        style.configure(
            "Vertical.TScrollbar",
            background=RAISED,
            troughcolor=BG,
            borderwidth=0,
            arrowcolor=MUTED,
        )

    def label(self, parent, text="", muted=False, **kwargs):
        return ttk.Label(
            parent, text=text, style="Muted.TLabel" if muted else "TLabel", **kwargs
        )

    def button(self, parent, text, callback, active=False, managed=False):
        button = ttk.Button(
            parent,
            text=text,
            command=callback,
            style="Accent.TButton" if active else "TButton",
        )
        if managed:
            self.action_buttons.append(button)
        return button

    def _build(self):
        shell = ttk.Frame(self.root, padding=22)
        shell.pack(fill="both", expand=True)
        header = ttk.Frame(shell)
        header.pack(fill="x", pady=(0, 16))
        title = ttk.Frame(header)
        title.pack(side="left")
        self.label(title, "DRIVER AI  /  ПАНЕЛЬ СЕРВЕРА", muted=True).pack(anchor="w")
        ttk.Label(title, text="Управление симуляцией", style="Title.TLabel").pack(
            anchor="w", pady=(4, 0)
        )
        self.power = tk.Canvas(
            header,
            width=72,
            height=42,
            bg=BG,
            highlightthickness=1,
            highlightbackground=BG,
            highlightcolor=BLUE,
            takefocus=True,
            cursor="hand2",
        )
        self.power.pack(side="right", padx=(16, 0))
        self.power.bind("<Button-1>", lambda event: self.toggle_server())
        self.power.bind("<space>", lambda event: self.toggle_server())
        self.power.bind("<Return>", lambda event: self.toggle_server())
        state_box = ttk.Frame(header)
        state_box.pack(side="right")
        self.power_text = self.label(state_box, "Проверяем сервер…")
        self.power_text.pack(anchor="e")
        self.power_hint = self.label(
            state_box, "Основной сервер · порт " + str(self.controller.port), muted=True
        )
        self.power_hint.pack(anchor="e", pady=(4, 0))
        chooser = ttk.Frame(header)
        chooser.pack(side="right", padx=24)
        self.label(chooser, "Сценарий", muted=True).pack(anchor="w")
        self.scenario_choice = tk.StringVar(value=SCENARIOS[self.scenario])
        self.scenario_selector = ttk.Combobox(chooser, textvariable=self.scenario_choice,
            values=tuple(SCENARIOS.values()), state="readonly", width=15)
        self.scenario_selector.pack(anchor="w", pady=(4, 0))
        self.scenario_selector.bind("<<ComboboxSelected>>", self._scenario_changed)
        self.notice = self.label(
            shell, "Подключение к локальному серверу…", muted=True, wraplength=1190
        )
        self.notice.pack(fill="x", pady=(0, 12))
        self.tabs = ttk.Notebook(shell)
        self.tabs.pack(fill="both", expand=True)
        pages = {}
        for name in (
            "Обзор",
            "Карта",
            "Заказы",
            "Водители",
            "График",
            "Поездки",
            "События",
            "Подключение",
            "Журнал",
        ):
            pages[name] = ttk.Frame(self.tabs, padding=(12, 16))
            self.tabs.add(pages[name], text=name)
        self.pages = pages
        overview = pages["Обзор"]
        self.overview_canvas = tk.Canvas(overview, bg=BG, highlightthickness=0)
        overview_scroll = ttk.Scrollbar(
            overview, orient="vertical", command=self.overview_canvas.yview
        )
        self.overview_canvas.configure(yscrollcommand=overview_scroll.set)
        overview_scroll.pack(side="right", fill="y")
        self.overview_canvas.pack(side="left", fill="both", expand=True)
        overview_body = ttk.Frame(self.overview_canvas)
        overview_window = self.overview_canvas.create_window(
            (0, 0), window=overview_body, anchor="nw"
        )
        self.overview_canvas.bind(
            "<Configure>",
            lambda event: self.overview_canvas.itemconfigure(
                overview_window, width=event.width
            ),
        )
        overview_body.bind(
            "<Configure>",
            lambda event: self.overview_canvas.configure(
                scrollregion=self.overview_canvas.bbox("all")
            ),
        )
        self._overview(overview_body)

        def wheel(event):
            self.overview_canvas.yview_scroll(-int(event.delta / 120), "units")

        def bind_wheel(widget):
            if isinstance(widget, ttk.Treeview):
                return
            widget.bind("<MouseWheel>", wheel, add="+")
            for child in widget.winfo_children():
                bind_wheel(child)

        bind_wheel(overview_body)
        self.overview_canvas.bind("<MouseWheel>", wheel)
        self.city_map = CityMapView(
            pages["Карта"], self.controller.root / "runs/city-map"
        )
        pages["Карта"].configure(style="CityMap.TFrame")
        self.city_map.pack(fill="both", expand=True)
        self._orders(pages["Заказы"])
        self._drivers(pages["Водители"])
        self.throughput = ThroughputView(pages["График"], self.record_detail)
        self.throughput.pack(fill="both", expand=True)
        self._trips(pages["Поездки"])
        self.event_caption = self.label(
            pages["События"],
            "Последние события за 5 минут времени симуляции · до 500 записей",
            muted=True,
        )
        self.event_caption.pack(anchor="w", pady=(0, 10))
        self.events = Table(
            pages["События"],
            [
                ("time", "Время", 175),
                ("event", "Событие", 235),
                ("order_id", "Заказ", 130),
                ("driver_id", "Водитель", 120),
                ("price", "Цена", 120),
            ],
        )
        self.events.pack(fill="both", expand=True)
        self.recorded_panel = RecordedPanel(self.tabs, self.controller.root,
                                            on_change=self._recorded_changed)
        self.tabs.insert(0, self.recorded_panel, text="Записанная смена")
        self._connection(pages["Подключение"])
        self.label(
            pages["Журнал"],
            "Последние 40 КБ каждого журнала · новые строки обновляются автоматически",
            muted=True,
        ).pack(anchor="w", pady=(0, 10))
        self.logs = self._text(pages["Журнал"])
        footer = ttk.Frame(shell)
        footer.pack(fill="x", pady=(14, 0))
        self.updated = self.label(footer, "Ожидание данных", muted=True)
        self.updated.pack(side="left")
        self.button(footer, "Сохранить сводку", self.export).pack(side="right")
        self.button(footer, "Обновить", self.refresh).pack(side="right", padx=8)
        self._power_draw(False)
        self._scenario_tabs()
        self._buttons()

    def _scenario_tabs(self):
        recorded = self.scenario == "recorded"
        for name, page in self.pages.items():
            shared = name in {"Подключение", "Журнал"}
            self.tabs.tab(page, state="normal" if shared or not recorded else "hidden")
        self.tabs.tab(self.recorded_panel, state="normal" if recorded else "hidden")
        self.tabs.select(self.recorded_panel if recorded else self.pages["Обзор"])
        active = self.recorded_panel.controller if recorded else self.controller
        self.power_hint.configure(text=("Запись CSV" if recorded else "Город") + " · порт " + str(active.port))

    def _scenario_changed(self, event=None):
        selected = next(key for key, label in SCENARIOS.items() if label == self.scenario_choice.get())
        # Both views use their existing single operation queue. A selector
        # change never stops a server or overlaps an in-flight UI operation.
        if self.busy or self.recorded_panel.busy:
            self.scenario_choice.set(SCENARIOS[self.scenario])
            return
        if selected == self.scenario:
            return
        self.scenario = selected
        self._scenario_tabs()
        if selected == "recorded":
            self._recorded_changed(self.recorded_panel.current, False)
        else:
            self._receive((self.city_state, self.city_logs))
        self._buttons()
        self.refresh()

    def _recorded_changed(self, state, busy, error=""):
        self.recorded_state = dict(state)
        if error:
            self.recorded_state["error"] = error
        if self.scenario != "recorded":
            self._buttons()
            return
        process = state.get("process_state", "checking")
        self.server_state = process
        self._power_draw(process in {"starting", "running", "stopping"})
        labels = {"running": "Сервер включён" if state.get("ready") else "Сервер готовится",
                  "starting": "Сервер готовится", "stopping": "Сервер выключается",
                  "stopped": "Сервер выключен", "unavailable": "Сервер недоступен панели"}
        self.power_text.configure(text=labels.get(process, "Проверяем сервер…"),
                                  foreground=ACCENT if state.get("ready") else MUTED)
        simulation = state.get("simulation") or {}
        messages = {"idle": "Сервер подготовлен. Кнопка «Начать прогон» запускает время записи.",
                    "running": "Запись CSV воспроизводится в реальном времени 1×.",
                    "finished": "Запись завершена. Для нового прогона выключите и снова подготовьте сервер."}
        message = error or state.get("error") or state.get("message") or (
            messages.get(simulation.get("status", "idle"), "") if state.get("ready") else "Подготовка архива и моделей…")
        self.notice.configure(text=self.recorded_panel.run_title(state) + "\n" + message,
            foreground=RED if error or state.get("error") else MUTED)
        self.updated.configure(text="Запись CSV · " +
            ("обновление…" if busy else "Получено: " + datetime.now().strftime("%H:%M:%S")))
        if not busy:
            self._set_text(self.logs, self.recorded_panel.controller.logs())
        self._connection_text()
        self._buttons()

    def _overview(self, page):
        clock = ttk.Frame(page)
        clock.pack(fill="x")
        self.label(clock, "ВРЕМЯ ГОРОДА  ·  ASIA/YAKUTSK", muted=True).pack(anchor="w")
        self.clock = self.label(clock, "—", font=("Segoe UI Semibold", 27))
        self.clock.pack(anchor="w", pady=(3, 2))
        self.clock_hint = self.label(
            clock,
            "Выберите день и время старта внутри этих суток.",
            muted=True,
            wraplength=980,
        )
        self.clock_hint.pack(anchor="w")
        self.period_label = self.label(clock, "Период: —", muted=True)
        self.period_label.pack(anchor="w", pady=(4, 0))
        self.period_hint = self.label(
            clock,
            "Одни календарные сутки: 00:00:00–23:59:59. График показывает весь выбранный день.",
            muted=True,
            wraplength=980,
        )
        self.period_hint.pack(anchor="w", pady=(3, 0))

        def fit_clock(event):
            for label in (self.clock_hint, self.period_hint):
                label.configure(wraplength=max(240, event.width - 8))

        clock.bind("<Configure>", fit_clock)
        controls = ttk.Frame(page)
        controls.pack(fill="x", pady=(14, 8))
        self.play = self.button(
            controls, "▶  Продолжить", self.toggle_play, active=True, managed=True
        )
        self.play.pack(side="left")
        self.advance_minute = self.button(
            controls,
            "+1 мин",
            lambda: self.control({"advance_seconds": 60}),
            managed=True,
        )
        self.advance_minute.pack(side="left", padx=(8, 4))
        self.advance_five_minutes = self.button(
            controls,
            "+5 мин",
            lambda: self.control({"advance_seconds": 300}),
            managed=True,
        )
        self.advance_five_minutes.pack(side="left", padx=(4, 12))
        self.label(controls, "Скорость", muted=True).pack(side="left", padx=(0, 8))
        self.speed = ttk.Combobox(
            controls, values=("1×", "10×", "60×"), state="readonly", width=5
        )
        self.speed.set("1×")
        self.speed.pack(side="left")
        self.speed.bind(
            "<<ComboboxSelected>>",
            lambda event: self.control(
                {"speed": int(self.speed.get().replace("×", ""))}
            ),
        )
        self.date = tk.StringVar()
        self.time = tk.StringVar()
        selection = ttk.Frame(page)
        selection.pack(fill="x", pady=(3, 6))
        self.label(selection, "День симуляции", muted=True).pack(side="left")
        self.date_entry = ttk.Entry(selection, textvariable=self.date, width=12)
        self.date_entry.pack(side="left", padx=(8, 16))
        self.label(selection, "Старт внутри дня", muted=True).pack(side="left")
        self.time_entry = ttk.Entry(selection, textvariable=self.time, width=9)
        self.time_entry.pack(side="left", padx=8)
        self.new_run = self.button(
            selection, "Новый прогон", self.seek, managed=True
        )
        self.new_run.pack(side="left", padx=(4, 0))
        self.range_label = self.label(
            page, "Дата: ГГГГ-ММ-ДД · время: ЧЧ:ММ:СС", muted=True
        )
        self.range_label.pack(anchor="w", pady=(0, 15))
        metrics = ttk.Frame(page)
        metrics.pack(fill="x")
        for i, (key, title) in enumerate(
            (
                ("current_open_orders", "Открытые заказы"),
                ("active_trips", "Активные поездки"),
                ("waiting_drivers", "Ожидающие водители"),
                ("taken_by_other_drivers", "Другие водители · за день"),
                ("taken_by_user", "Перехваты · этот прогон"),
                ("registered", "Водители приложения"),
            )
        ):
            frame = tk.Frame(metrics, bg=SURFACE, padx=14, pady=12)
            frame.grid(
                row=i // 3, column=i % 3, sticky="nsew", padx=(0, 8), pady=(0, 8)
            )
            metrics.columnconfigure(i % 3, weight=1)
            value = tk.Label(
                frame,
                text="—",
                fg=TEXT,
                bg=SURFACE,
                font=("Segoe UI Semibold", 23),
                anchor="w",
            )
            value.pack(fill="x")
            tk.Label(frame, text=title, fg=MUTED, bg=SURFACE, anchor="w").pack(
                fill="x", pady=(3, 0)
            )
            self.metric_labels[key] = value
        bottom = ttk.Frame(page)
        bottom.pack(fill="both", expand=True, pady=(10, 0))
        left = ttk.Frame(bottom)
        left.pack(side="left", fill="both", expand=True, padx=(0, 16))
        self.label(
            left, "Заказы по районам сейчас", font=("Segoe UI Semibold", 12)
        ).pack(anchor="w", pady=(0, 8))
        self.zones = Table(
            left,
            [("zone", "Район точки А", 135), ("open_orders", "Открытые заказы", 150)],
            height=5,
        )
        self.zones.pack(fill="both", expand=True)
        right = ttk.Frame(bottom, width=560)
        right.pack(side="right", fill="both", expand=True)
        self.label(
            right, "Архив и границы данных", font=("Segoe UI Semibold", 12)
        ).pack(anchor="w", pady=(0, 8))
        self.coverage = self.label(
            right, "Ожидание данных", muted=True, wraplength=540, justify="left"
        )
        self.coverage.pack(anchor="w")
        self.warning = self.label(
            right,
            "Воспроизведение архива. Модели не переобучаются.",
            muted=True,
            wraplength=540,
            justify="left",
        )
        self.warning.pack(anchor="w", pady=(10, 0))

    def _orders(self, page):
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(0, 10))
        self.order_caption = self.label(
            bar, "Все активные заказы, ожидающие водителя", muted=True
        )
        self.order_caption.pack(side="left")
        self.button(bar, "Данные заказа", self.order_detail).pack(side="right")
        self.orders = Table(
            page,
            [
                ("order_id", "Заказ", 90),
                ("from_zone", "Район А", 75),
                ("to_zone", "Район Б", 75),
                ("fare", "Цена пассажира", 115),
                ("csv_price", "Рекомендация CSV", 150),
                ("created", "Появление", 170),
                ("closes", "Принятие по CSV", 170),
                ("km", "Км", 75),
                ("duration", "Минут", 75),
                ("waiting", "Ожидает", 120),
            ],
            details=lambda row: self.order_detail(),
        )
        self.orders.pack(fill="both", expand=True)
        self.label(
            page,
            "Все ожидающие заказы без ограничения строк. Двойной щелчок — характеристики. Рекомендация CSV — исходное поле; персональная AI-ставка доступна в данных водителя.",
            muted=True,
            wraplength=1120,
        ).pack(anchor="w", pady=(12, 0))

    def _drivers(self, page):
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(0, 10))
        self.driver_caption = self.label(
            bar,
            "Ожидающие водители приложения и архива CSV",
            muted=True,
        )
        self.driver_caption.pack(side="left")
        self.button(bar, "Данные водителя", self.driver_detail, managed=True).pack(
            side="right"
        )
        self.drivers = Table(
            page,
            [
                ("driver_id", "Водитель", 90),
                ("source_label", "Источник", 120),
                ("zone_label", "Район", 110),
                ("state_label", "Состояние", 110),
                ("waiting", "Ожидает", 120),
                ("evidence", "Наблюдение", 175),
                ("next_event", "Следующее событие CSV", 175),
                ("completed_in_run", "Завершено за период", 110),
                ("revenue", "Выручка за период", 130),
            ],
            details=lambda row: self.driver_detail(),
        )
        self.drivers.pack(fill="both", expand=True)
        self.label(
            page,
            "Показаны водители с подтверждённым ожиданием, включая архив. * — последний наблюдавшийся район, не текущий GPS. Водители с неизвестным состоянием не считаются свободными.",
            muted=True,
            wraplength=1120,
        ).pack(anchor="w", pady=(12, 0))

    def _trips(self, page):
        tabs = ttk.Notebook(page)
        tabs.pack(fill="both", expand=True)
        mine, archive, displaced = (ttk.Frame(tabs, padding=(0, 12)) for _ in range(3))
        tabs.add(mine, text="Заказы водителей приложения")
        tabs.add(archive, text="Активные поездки из CSV")
        tabs.add(displaced, text="Водители после перехвата")
        claim_bar = ttk.Frame(mine)
        claim_bar.pack(fill="x", pady=(0, 8))
        self.claim_caption = self.label(
            claim_bar, "Перехваты текущего прогона · до 500 последних", muted=True
        )
        self.claim_caption.pack(side="left")
        self.button(claim_bar, "Подробности / Логи", self.trip_detail).pack(side="right")
        self.claims = Table(
            mine,
            [
                ("order_id", "Заказ", 100),
                ("assigned_driver_id", "Водитель", 100),
                ("state_label", "Состояние", 120),
                ("fare", "Принятая цена", 120),
                ("from_zone", "Район А", 80),
                ("to_zone", "Район Б", 80),
                ("claimed", "Принят", 170),
                ("done", "Завершён", 170),
                ("archive_driver_id", "Исходный водитель", 150),
            ],
            details=self.trip_detail,
        )
        self.claims.pack(fill="both", expand=True)
        self.label(mine, "Двойной щелчок или Enter — этапы запроса, реальные задержки и характеристики поездки.",
                   muted=True).pack(anchor="w", pady=(8, 0))
        archive_bar = ttk.Frame(archive)
        archive_bar.pack(fill="x", pady=(0, 8))
        self.label(
            archive_bar,
            "Известные активные поездки по архиву · до 500. Координаты машин между событиями неизвестны.",
            muted=True,
        ).pack(side="left")
        self.button(archive_bar, "Подробности / Логи", lambda: self.trip_detail(self.npc.selected(), use_claim_selection=False)).pack(side="right")
        self.npc = Table(
            archive,
            [
                ("driver_id", "Водитель", 110),
                ("order_id", "Заказ", 110),
                ("from_zone", "Район А", 100),
                ("to_zone", "Район Б", 100),
                ("accepted", "Принятие", 180),
                ("done", "Завершение по CSV", 180),
                ("fare", "Цена", 120),
            ],
            details=lambda row: self.trip_detail(row, use_claim_selection=False),
        )
        self.npc.pack(fill="both", expand=True)
        self.label(
            displaced,
            "Исходные водители последних 10 перехватов · до следующей участвующей архивной ставки",
            muted=True,
        ).pack(anchor="w", pady=(0, 8))
        self.displaced = Table(
            displaced,
            [
                ("driver_id", "Водитель", 100),
                ("state_label", "Состояние", 140),
                ("zone", "Последний район", 130),
                ("suppressed_order_id", "Пропущенный заказ", 150),
                ("next_archive_bid_at", "Следующая ставка", 190),
            ],
        )
        self.displaced.pack(fill="both", expand=True)

    def _connection(self, page):
        self.label(
            page, "Подключение Android-приложения", font=("Segoe UI Semibold", 19)
        ).pack(anchor="w", pady=(0, 10))
        self.connection = self._text(page)
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(12, 0))
        self.button(
            bar, "Открыть страницу APK", self.open_apk
        ).pack(side="left")
        self.button(bar, "Скопировать адреса и код", self.copy_connection).pack(
            side="left", padx=8
        )
        self._connection_text()

    def _text(self, parent):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        widget = tk.Text(
            frame,
            bg=SURFACE,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            padx=16,
            pady=14,
            wrap="word",
            state="disabled",
            font=("Consolas", 10),
        )
        bar = ttk.Scrollbar(frame, orient="vertical", command=widget.yview)
        widget.configure(yscrollcommand=bar.set)
        widget.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")
        return widget

    def _set_text(self, widget, text):
        if widget.get("1.0", "end-1c") == text:
            return
        old_view = widget.yview()
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")
        if old_view:
            widget.yview_moveto(old_view[0])

    def _connection_text(self):
        if self.scenario == "recorded":
            controller = self.recorded_panel.controller
            state = self.recorded_state
            info = state.get("server") or {}
            recording = state.get("recording") or {}
            simulation = state.get("simulation") or {}
            code = info.get("pairing_code", controller.config["pairing_code"])
            driver = recording.get("driver_id", simulation.get("driver_id")) or "появится после подготовки CSV"
            folder = info.get("folder") or controller.config.get("folder") or self.recorded_panel.folder.get()
            self.connection_text = (
                "Сценарий: Запись CSV · порт " + str(controller.port)
                + "\n\nАдреса компьютера для телефона (нужна одна локальная сеть):\n"
                + ("\n".join(controller.addresses()) or controller.base)
                + "\n\nКод подключения: " + str(code)
                + "\nВодитель из выбранной записи: " + str(driver)
                + "\nСмена: " + str(recording.get("shift_id", simulation.get("shift_id")) or "появится после подготовки CSV")
                + "\n\nAPK: <адрес компьютера>/demo/app.apk"
                + "\nНа этом компьютере: " + controller.base
                + "\n\nПапка исходных CSV (только чтение):\n" + str(folder)
                + "\n\nГотовность: " + ("готов к подключению" if state.get("ready") else "ещё не подтверждена")
                + "\n\nГлавный тумблер подготавливает или выключает сервер. Время запускается отдельно кнопкой «Начать прогон»."
                + "\nЗакрытие панели и смена сценария оставляют сервер работать. После выключения следующий прогон начинается заново."
            )
            self._set_text(self.connection, self.connection_text)
            return
        config = self.controller.config
        info = self.snapshot["server"] if self.snapshot else {}
        addresses = (
            "\n".join(self.controller.addresses())
            or "Не удалось определить адрес локальной сети"
        )
        model_text = "\n".join(
            f"  {m['name']}: {number(m['bytes'])} байт\n  {m['path']}"
            for m in info.get("models", [])
        )
        self.connection_text = (
            "Адреса компьютера для телефона (нужна одна локальная сеть):\n"
            + addresses
            + "\n\nКод подключения: "
            + str(info.get("pairing_code", config["pairing_code"]))
            + "\nAPK: <адрес компьютера>/demo/app.apk\n\nНа этом компьютере: "
            + self.controller.base
            + "\n\nДемонстрационная база:\n"
            + str(info.get("database", self.controller.database))
            + "\n\nИсходный архив (только чтение):\n"
            + str(
                info.get(
                    "source_database",
                    self.controller.root / "data/server/city-v1.sqlite3",
                )
            )
            + "\n\nМодели прогноза:\n"
            + (model_text or "Сведения появятся после запуска сервера")
            + "\n\nГолосовая модель: "
            + (
                "файлы найдены"
                if info.get("voice_model_present")
                else "нет подтверждения"
            )
            + "\nМодель смыслового поиска: "
            + (
                "файлы найдены"
                if info.get("intent_model_present")
                else "нет подтверждения"
            )
            + "\n\nЗакрытие этого окна оставляет сервер работать. Выключение тумблером сохраняет прогон и останавливает сервер."
        )
        self._set_text(self.connection, self.connection_text)

    def _power_draw(self, enabled):
        self.power.delete("all")
        color = ACCENT if enabled else "#49576b"
        self.power.create_oval(4, 6, 34, 36, fill=color, outline=color)
        self.power.create_oval(38, 6, 68, 36, fill=color, outline=color)
        self.power.create_rectangle(19, 6, 53, 36, fill=color, outline=color)
        x = 40 if enabled else 7
        self.power.create_oval(
            x, 9, x + 24, 33, fill=BG if enabled else "#d5dce6", outline=""
        )

    def _submit(self, job, callback=None, label=""):
        if self.busy:
            return
        self.busy = True
        self._buttons()
        if label:
            self.notice.configure(text=label, foreground=BLUE)

        def done(future):
            try:
                self.results.put((callback, future.result(), None))
            except Exception as exc:
                self.results.put((callback, None, str(exc)))

        self.executor.submit(job).add_done_callback(done)

    def _drain(self):
        if self.closed:
            return
        try:
            while True:
                callback, result, error = self.results.get_nowait()
                self.busy = False
                if error:
                    self.notice.configure(text=error, foreground=RED)
                elif callback:
                    try:
                        callback(result)
                    except Exception as exc:
                        self.notice.configure(
                            text="Не удалось обновить окно: " + str(exc), foreground=RED
                        )
                self._buttons()
        except queue.Empty:
            pass
        self.root.after(100, self._drain)

    def _poll(self):
        if not self.closed:
            self.refresh()
            self.root.after(5000, self._poll)

    def refresh(self):
        if self.scenario == "recorded":
            self.recorded_panel.refresh_once()
            return
        self._submit(lambda: self._refresh_data("city"), self._receive)

    def _refresh_data(self, scenario=None):
        if (scenario or self.scenario) == "recorded":
            # RecordedPanel alone owns its network/mutation queue. Never read
            # the city DB, geometry, or city process for the recorded scenario.
            return dict(self.recorded_state), self.recorded_panel.controller.logs()
        state, logs = self.controller.status(), self.controller.logs()
        try:
            snapshot = state.get("snapshot") or self.snapshot
            source = (
                Path(snapshot["server"]["source_database"])
                if snapshot
                else archive_for_demo(self.controller.database)
            )
            stat = source.stat()
            key = (str(source.resolve()), stat.st_size, stat.st_mtime_ns)
            if self.map_cache_key != key:
                self.map_cache = load_layout(source)
                self.map_cache_key = key
            geometry = {"layout": self.map_cache}
        except Exception as exc:
            geometry = {"layout": None, "error": str(exc)}
        return state, logs, geometry

    def _receive(self, response):
        state, logs = response[:2]
        self.city_state, self.city_logs = state, logs
        if state.get("snapshot"):
            self.snapshot = state["snapshot"]
        if self.scenario != "city":
            return
        if len(response) > 2:
            self.city_map.set_layout(**response[2])
        self.server_state = state["state"]
        self._set_text(self.logs, logs)
        running = self.server_state == "running"
        self._power_draw(running)
        labels = {
            "running": "Сервер включён",
            "stopped": "Сервер выключен",
            "starting": "Сервер запускается",
            "unavailable": "Сервер недоступен панели",
        }
        self.power_text.configure(
            text=labels.get(self.server_state, "Проверяем сервер"),
            foreground=ACCENT if running else MUTED,
        )
        if running:
            self.snapshot = state["snapshot"]
            self._render(self.snapshot)
            self.notice.configure(
                text="Сервер отвечает · состояние обновляется каждые 5 секунд",
                foreground=MUTED,
            )
            self.updated.configure(
                text="Получено: "
                + datetime.now().strftime("%H:%M:%S")
                + " · PID "
                + str(self.snapshot["server"]["pid"])
            )
        else:
            self.city_map.set_snapshot(self.snapshot, live=False)
            self.throughput.set_live(False)
            self.notice.configure(
                text=state.get("message", "")
                + (" · ниже последняя полученная сводка" if self.snapshot else ""),
                foreground=BLUE if self.server_state == "starting" else MUTED,
            )
            self.updated.configure(
                text="Данные не обновляются · сервер "
                + ("загружается" if self.server_state == "starting" else "недоступен")
            )
        self._connection_text()

    def _render(self, data):
        self.city_map.set_snapshot(data)
        self.throughput.set_live(True)
        self.throughput.set_data(data.get("throughput"))
        sim = data["simulation"]
        at = stamp(sim["simulated_at"])
        self.clock.configure(text=at)
        finished = bool(sim.get("period_finished"))
        mode = (
            "Период завершён"
            if finished
            else "Воспроизведение" if sim["running"] else "Пауза"
        )
        self.clock_hint.configure(
            text=f"{mode} · {sim['speed']}× · прогон {sim['run_id'][:12]}"
        )
        period_start = stamp(sim.get("period_start") or at[:10] + " 00:00:00")
        period_end = stamp(sim.get("period_end") or at[:10] + " 23:59:59")
        period_text = f"Период: {period_start} — {period_end}"
        if sim.get("start_at"):
            period_text += f"\nСтарт прогона: {stamp(sim['start_at'])}"
        self.period_label.configure(text=period_text)
        period_note = sim.get("period_message")
        if not period_note:
            if finished:
                period_note = "Чтобы продолжить, выберите день и начните новый прогон."
            else:
                period_note = (
                    "Время старта — точка внутри выбранных суток. "
                    "График показывает CSV за весь день."
                )
        playback_end = sim.get("playback_end")
        if (
            playback_end
            and stamp(playback_end) < period_end
            and not sim.get("period_message")
        ):
            period_note += f" Данные архива заканчиваются {stamp(playback_end)}."
        self.period_hint.configure(text=period_note)
        self.play.configure(
            text=(
                "Период завершён"
                if finished
                else "Ⅱ  Пауза" if sim["running"] else "▶  Продолжить"
            )
        )
        self.speed.set(str(sim["speed"]) + "×")
        if not self.date.get():
            initial_start = stamp(sim.get("start_at") or sim["simulated_at"])
            self.date.set(initial_start[:10])
            self.time.set(initial_start[11:19])
        self.range_label.configure(
            text=f"Архив: {stamp(sim['source_start'])} — {stamp(sim['source_end'])}"
        )
        stats = dict(
            sim["stats"],
            waiting_drivers=data.get("drivers_total"),
            registered=len(data["clients"]),
        )
        for key, label in self.metric_labels.items():
            label.configure(text=number(stats.get(key)))
        self.zones.update_rows(data["zones"], lambda row: row["zone"])
        cov = data["coverage"]
        self.coverage.configure(
            text=(
                f"Всего в архиве: {number(cov['orders_total'])}\n"
                f"С известным циклом: {number(cov['orders_with_timed_lifecycle'])}\n"
                f"Исключены отменённые: {number(cov['excluded_cancelled'])}\n"
                f"Без полного цикла: {number(cov['orders_with_unknown_lifecycle'])}\n"
                "Точное число свободных машин и GPS между событиями неизвестны."
            )
        )
        self.warning.configure(
            text=sim["model_warning"]
            + "\nИсходные CSV и веса сохраняются без изменений."
        )
        self.orders.update_rows(
            [
                dict(
                    r,
                    _raw=r,
                    fare=money(r["passenger_price"]),
                    csv_price=money(r["recommended_price"]),
                    created=stamp(r["created_ts"]),
                    closes=stamp(r.get("archive_accept_ts")),
                    km=round(r["trip_distance_m"] / 1000, 2),
                    duration=round(r["trip_duration_s"] / 60, 1),
                    waiting=elapsed(r.get("waiting_seconds")),
                )
                for r in data["orders"]
            ],
            lambda r: r["order_id"],
        )
        self.order_caption.configure(
            text=(
                f"Ожидают водителя: {number(data['orders_total'])} · показаны все {len(data['orders'])}"
                if data.get("orders_total") == len(data["orders"])
                else f"Ожидают водителя: {number(data.get('orders_total', sim['stats']['current_open_orders']))} · получено {len(data['orders'])} · для полного списка обновите сервер"
            )
        )
        waiting_drivers = data.get("drivers", [])
        self.drivers.update_rows(
            [
                dict(
                    c,
                    _raw=c,
                    state_label=STATUS.get(c["status"], c["status"]),
                    source_label=SOURCE.get(c.get("source"), c.get("source", "—")),
                    zone_label=(
                        str(c.get("zone") or "Нет данных")
                        + (" *" if c.get("zone_is_last_observation") else "")
                    ),
                    waiting=elapsed(c.get("waiting_seconds")),
                    evidence=stamp(c.get("evidence_at")),
                    next_event=stamp(c.get("next_archive_event_at")),
                    revenue=money(c.get("revenue_in_run")),
                )
                for c in waiting_drivers
            ],
            lambda c: c.get("source", "app") + ":" + c["driver_id"],
        )
        self.driver_caption.configure(
            text=(
                f"Ожидают заказ: {number(data.get('drivers_total', len(waiting_drivers)))} · "
                f"приложение {sum(c.get('source') == 'app' for c in waiting_drivers)} / "
                f"архив {sum(c.get('source') == 'archive' for c in waiting_drivers)}"
                if "drivers" in data
                else "Для списка ожидающих водителей обновите сервер"
            )
        )
        self.claims.update_rows(
            [
                dict(
                    r,
                    run_id=r.get("run_id") or sim.get("run_id"),
                    state_label=STATUS.get(r["status"], r["status"]),
                    fare=money(r["offered_price"]),
                    claimed=stamp(r.get("claimed_ts")),
                    done=stamp(r.get("replay_done_ts")),
                )
                for r in reversed(data["claims"])
            ],
            lambda r: r["order_id"],
        )
        self.claim_caption.configure(
            text=f"Перехватов в текущем прогоне: {data['claims_total']} · показано {len(data['claims'])}"
        )
        self.npc.update_rows(
            [
                dict(
                    r,
                    run_id=r.get("run_id") or sim.get("run_id"),
                    fare=money(r["bid_price"]),
                    accepted=stamp(r["accept_ts"]),
                    done=stamp(r["done_ts"]),
                )
                for r in data["archive_active_trips"]
            ],
            lambda r: r["order_id"],
        )
        displaced = {
            r["driver_id"]: dict(
                r,
                state_label=STATUS.get(r["status"], r["status"]),
                zone=r.get("zone") or "Нет данных",
            )
            for r in sim["displaced_drivers"]
        }
        self.displaced.update_rows(list(displaced.values()), lambda r: r["driver_id"])
        self.events.update_rows(
            [
                dict(
                    r,
                    row_id=str(i),
                    time=stamp(r["at"]),
                    event=EVENT.get(r["kind"], r["kind"]),
                    driver_id=r.get("driver_id") or "—",
                    price=money(r.get("price")),
                )
                for i, r in enumerate(reversed(data["events"]))
            ],
            lambda r: r["row_id"],
        )
        self.event_caption.configure(
            text="События за 5 минут времени симуляции · до 500 записей"
            + (
                " · окно превышает 5000 событий, показана часть"
                if data["event_window_truncated"]
                else ""
            )
        )

    def _buttons(self):
        recorded = self.scenario == "recorded"
        child_busy = self.recorded_panel.busy
        self.scenario_selector.configure(state="disabled" if self.busy or child_busy else "readonly")
        enabled = not recorded and self.server_state == "running" and not self.busy
        for button in self.action_buttons:
            button.configure(state="normal" if enabled else "disabled")
        finished = bool(
            self.snapshot and self.snapshot["simulation"].get("period_finished")
        )
        playback_enabled = enabled and not finished
        for button in (self.play, self.advance_minute, self.advance_five_minutes):
            button.configure(state="normal" if playback_enabled else "disabled")
        self.speed.configure(state="readonly" if playback_enabled else "disabled")
        clickable = (not child_busy and self.server_state in {"running", "starting", "stopped"}) if recorded else (
            not self.busy and self.server_state in {"running", "stopped"})
        self.power.configure(
            cursor=(
                "hand2" if clickable else "watch"
            )
        )

    def toggle_server(self):
        if self.scenario == "recorded":
            # Use the tab's one controller and one executor. This switch only
            # prepares/stops its process; starting its clock is a separate act.
            if self.recorded_panel.busy:
                return
            process = self.recorded_panel.current.get("process_state")
            if process in {"starting", "running"}:
                self.recorded_panel.stop()
            elif process == "stopped":
                self.recorded_panel.prepare()
            return
        if self.busy or self.server_state not in {"running", "stopped"}:
            return
        turning_off = self.server_state == "running"

        def job():
            if turning_off:
                self.controller.stop()
            else:
                self.controller.start()
            return self.controller.status(), self.controller.logs()

        self._submit(
            job,
            self._receive,
            (
                "Сохраняем прогон и выключаем сервер…"
                if turning_off
                else "Запускаем сервер…"
            ),
        )

    def control(self, body):
        if self.scenario != "city" or self.server_state != "running" or self.busy:
            return
        if (
            self.snapshot
            and self.snapshot["simulation"].get("period_finished")
            and "at" not in body
            and (body.get("running") or body.get("advance_seconds", 0) > 0)
        ):
            self.notice.configure(
                text="Период завершён. Выберите день и начните новый прогон.",
                foreground=MUTED,
            )
            return

        def job():
            self.controller.api("simulation", body, timeout=45)
            return self.controller.status(), self.controller.logs()

        self._submit(job, self._receive, "Обновляем состояние симуляции…")

    def toggle_play(self):
        if self.snapshot:
            self.control({"running": not self.snapshot["simulation"]["running"]})

    def seek(self):
        try:
            value = datetime.strptime(
                self.date.get().strip() + " " + self.time.get().strip(),
                "%Y-%m-%d %H:%M:%S",
            )
        except ValueError:
            messagebox.showerror(
                "Проверьте дату",
                "Введите дату ГГГГ-ММ-ДД и время ЧЧ:ММ:СС.",
                parent=self.root,
            )
            return
        if not messagebox.askokcancel(
            "Новый прогон",
            "День симуляции: " + value.strftime("%Y-%m-%d")
            + " · 00:00:00–23:59:59.\n"
            "Начать воспроизведение с " + value.strftime("%H:%M:%S")
            + "? График покажет весь выбранный день.\n\n"
            "Это изменит время у всех водителей. Поездки и доходы прежнего прогона останутся в его истории; новый начнётся без перехватов.",
            parent=self.root,
        ):
            return
        self.control({"at": str(value), "running": False})

    def order_detail(self):
        row = self.orders.selected()
        if row:
            self.record_detail("Заказ " + row["order_id"], row.get("_raw", row))
        else:
            messagebox.showinfo(
                "Выберите заказ", "Выберите строку заказа в таблице.", parent=self.root
            )

    def record_detail(self, title, data):
        """Keep readable fields and the entire immutable snapshot inspectable."""
        if data is None:
            return
        window = tk.Toplevel(self.root)
        window.title(title)
        window.geometry("940x650")
        window.configure(bg=BG)
        body = ttk.Frame(window, padding=20)
        body.pack(fill="both", expand=True)
        self.label(body, title, font=("Segoe UI Semibold", 20)).pack(
            anchor="w", pady=(0, 12)
        )
        tabs = ttk.Notebook(body)
        tabs.pack(fill="both", expand=True)
        fields, raw = (ttk.Frame(tabs, padding=(0, 10)) for _ in range(2))
        tabs.add(fields, text="Характеристики")
        tabs.add(raw, text="Все данные")
        table = Table(fields, [("label", "Параметр", 290), ("value", "Значение", 550)])
        table.pack(fill="both", expand=True)
        primary = data.get("driver", data) if isinstance(data, dict) else {"data": data}
        rows = []
        for key, value in primary.items():
            if value is None:
                label = "Нет данных"
            elif isinstance(value, bool):
                label = "Да" if value else "Нет"
            elif key == "source":
                label = SOURCE.get(value, value)
            elif key == "status":
                label = STATUS.get(value, value)
            elif isinstance(value, (dict, list)):
                label = json.dumps(value, ensure_ascii=False)
            else:
                label = str(value)
            rows.append({"key": key, "label": FIELDS.get(key, key), "value": label})
        table.update_rows(rows, lambda row: row["key"])
        text = self._text(raw)
        self._set_text(text, json.dumps(data, ensure_ascii=False, indent=2))
        if isinstance(data, dict):
            for key, title_text in (
                ("shifts", "Смены"),
                ("bids", "Ставки"),
                ("trips", "Поездки"),
            ):
                records = data.get(key)
                if not isinstance(records, list):
                    continue
                page = ttk.Frame(tabs, padding=(0, 10))
                tabs.add(page, text=f"{title_text} ({len(records)})")
                note = "История до текущего времени симуляции"
                if data.get("history_limit"):
                    note += (
                        " · до " + str(data["history_limit"]) + " записей каждого типа"
                    )
                self.label(page, note, muted=True).pack(anchor="w", pady=(0, 6))
                columns = [
                    key
                    for key in (
                        "order_id",
                        "shift_id",
                        "shift_start",
                        "shift_end",
                        "bid_ts",
                        "accept_ts",
                        "done_ts",
                        "started_ts",
                        "from_zone",
                        "to_zone",
                        "bid_price",
                        "fare",
                        "outcome",
                        "rides",
                        "earnings",
                    )
                    if any(key in row for row in records)
                ]
                if columns:
                    table = Table(
                        page,
                        [(key, FIELDS.get(key, key), 150) for key in columns],
                        details=lambda row, heading=title_text: self.record_detail(
                            heading, row.get("_raw", row) if row else None
                        ),
                    )
                    table.pack(fill="both", expand=True)
                    table.update_rows(
                        [
                            dict(row, _row_id=str(index), _raw=row)
                            for index, row in enumerate(records)
                        ],
                        lambda row: row["_row_id"],
                    )
                else:
                    self.label(
                        page, "Нет записей до выбранного времени", muted=True
                    ).pack(anchor="w")
        self.label(
            body,
            "Снимок на момент открытия. Для обновления откройте данные повторно.",
            muted=True,
        ).pack(anchor="w", pady=(12, 0))
        return window

    def trip_detail(self, row=None, use_claim_selection=True):
        if row is None and use_claim_selection:
            row = self.claims.selected()
        if not row:
            messagebox.showinfo("Выберите поездку", "Выберите заказ в таблице поездок.", parent=self.root)
            return
        run_id = (self.snapshot or {}).get("simulation", {}).get("run_id", "")
        try:
            path, identity = log_path(row, run_id)
        except ValueError as error:
            messagebox.showinfo("Не удалось определить поездку", str(error), parent=self.root)
            return
        selected = {key: value for key, value in row.items()
                    if key not in {"state_label", "fare", "claimed", "done", "accepted"}}
        selected.update(identity)
        return TripLogWindow(self.root, lambda: self.controller.api(path, timeout=20), selected)

    def driver_detail(self):
        row = self.drivers.selected()
        if not row:
            messagebox.showinfo(
                "Выберите водителя",
                "Выберите строку водителя в таблице.",
                parent=self.root,
            )
            return
        self._submit(
            lambda: self.controller.api(
                "drivers/" + quote(row["driver_id"], safe=""), timeout=45
            ),
            lambda data: self._show_driver(row["driver_id"], data),
            "Получаем данные водителя…",
        )

    def _show_driver(self, driver, data):
        if "session" not in data or "income" not in data:
            return self.record_detail("Водитель " + driver, data)
        window = tk.Toplevel(self.root)
        window.title("Данные водителя " + driver)
        window.geometry("940x650")
        window.configure(bg=BG)
        body = ttk.Frame(window, padding=20)
        body.pack(fill="both", expand=True)
        session, income = data["session"], data["income"]
        self.label(body, "Водитель " + driver, font=("Segoe UI Semibold", 20)).pack(
            anchor="w"
        )
        self.label(
            body,
            f"Район {session['zone']} · {STATUS.get(session['status'], session['status'])} · {stamp(session['simulated_at'])}",
            muted=True,
        ).pack(anchor="w", pady=8)
        self.label(
            body,
            f"За день: {income['completed_rides']} поездок · выручка {money(income['gross_revenue'])}",
        ).pack(anchor="w", pady=(0, 16))
        tabs = ttk.Notebook(body)
        tabs.pack(fill="both", expand=True)
        for name, rows, columns, key in [
            (
                "Доступные заказы",
                [
                    dict(
                        r,
                        passenger=money(r["offered_price"]),
                        ai=money(r["ai_recommended_price"]),
                        benefit="Выгодный" if r["profitable"] else "Ниже порога",
                    )
                    for r in data["orders"]["orders"]
                ],
                [
                    ("order_id", "Заказ", 90),
                    ("from_zone", "Район А", 80),
                    ("to_zone", "Район Б", 80),
                    ("passenger", "Цена", 110),
                    ("ai", "AI ставка", 110),
                    ("benefit", "Оценка", 140),
                ],
                "order_id",
            ),
            (
                "Доходы",
                [dict(r, amount=money(r["fare"])) for r in income["trips"]],
                [
                    ("order_id", "Заказ", 100),
                    ("done_ts", "Завершён", 170),
                    ("from_label", "Откуда", 130),
                    ("to_label", "Куда", 130),
                    ("amount", "Сумма", 100),
                ],
                "order_id",
            ),
            (
                "Уведомления",
                [
                    dict(r, benefit="Выгодный" if r.get("profitable") else "—")
                    for r in data["notifications"]
                ],
                [
                    ("order_id", "Заказ", 100),
                    ("created_ts", "Создано", 170),
                    ("expires_ts", "Действует до", 170),
                    ("benefit", "Оценка", 130),
                ],
                "id",
            ),
        ]:
            page = ttk.Frame(tabs, padding=(0, 12))
            tabs.add(page, text=name)
            table = Table(page, columns)
            table.pack(fill="both", expand=True)
            table.update_rows(rows, lambda r, field=key: r[field])
        all_data = ttk.Frame(tabs, padding=(0, 12))
        tabs.add(all_data, text="Профиль и все данные")
        self._set_text(
            self._text(all_data), json.dumps(data, ensure_ascii=False, indent=2)
        )
        self.label(
            body,
            "Снимок на момент открытия. Для обновления откройте данные водителя повторно.",
            muted=True,
        ).pack(anchor="w", pady=(12, 0))

    def copy_connection(self):
        self._connection_text()
        self.root.clipboard_clear()
        self.root.clipboard_append(self.connection_text)
        self.notice.configure(text="Адреса и код скопированы", foreground=ACCENT)

    def open_apk(self):
        controller = self.recorded_panel.controller if self.scenario == "recorded" else self.controller
        webbrowser.open(controller.base)

    def export(self):
        snapshot = self.recorded_state if self.scenario == "recorded" else self.snapshot
        if not snapshot:
            messagebox.showinfo(
                "Нет данных",
                "Сначала включите сервер и дождитесь сводки.",
                parent=self.root,
            )
            return
        folder = self.controller.root / "runs/server-panel"
        folder.mkdir(parents=True, exist_ok=True)
        target = filedialog.asksaveasfilename(
            parent=self.root,
            initialdir=folder,
            initialfile="simulation-"
            + datetime.now().strftime("%Y%m%d-%H%M%S")
            + ".json",
            defaultextension=".json",
            filetypes=[("Сводка JSON", "*.json")],
        )
        if target:
            try:
                Path(target).write_text(
                    json.dumps(snapshot, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                self.notice.configure(
                    text="Сводка сохранена: " + target, foreground=ACCENT
                )
            except OSError as exc:
                messagebox.showerror("Не удалось сохранить", str(exc), parent=self.root)

    def close(self):
        self.closed = True
        self.recorded_panel.close()
        self.executor.shutdown(wait=False, cancel_futures=True)
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(
        description="Окно управления локальным сервером Driver AI"
    )
    parser.add_argument("--port", type=int, default=8000, help="Порт городского сценария (по умолчанию 8000)")
    parser.add_argument("--scenario", choices=tuple(SCENARIOS), default="recorded",
                        help="Сценарий панели: запись CSV (по умолчанию) или город")
    parser.add_argument(
        "--database",
        type=Path,
        default=None,
        help="Отдельная база для независимой демонстрации",
    )
    parser.add_argument(
        "--tab",
        choices=("overview", "map"),
        default="overview",
        help="Начальная вкладка панели",
    )
    args = parser.parse_args()
    root = tk.Tk()
    controller = ServerController(port=args.port, database=args.database)
    # Multiple shortcut clicks must not create competing start controls.
    guard = (controller.tools / f"server-panel-{args.port}.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            if guard.tell() == 0:
                guard.write(b"1")
                guard.flush()
            guard.seek(0)
            try:
                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                root.withdraw()
                messagebox.showinfo(
                    "Панель уже открыта",
                    "Панель управления уже работает. Переключитесь на её окно и выберите нужный сценарий.",
                    parent=root,
                )
                root.destroy()
                return
        panel = ServerPanel(root, controller, scenario="city" if args.tab == "map" else args.scenario)
        if args.tab == "map":
            panel.tabs.select(panel.pages["Карта"])
        root.mainloop()
    finally:
        guard.close()


if __name__ == "__main__":
    main()
