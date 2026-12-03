"""Read-only trip diagnostics; HTTP runs outside Tk and clock domains stay separate."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import math
import queue
import tkinter as tk
from tkinter import ttk
from urllib.parse import quote, urlencode


BG = "#111824"
TEXT = "#eef3fa"
MUTED = "#9dadc3"
RED = "#ff8b9a"
STATUS = {"accepted": "В поездке", "queued": "Следующий заказ", "completed": "Завершён",
          "pending": "Ещё не начата", "attempt": "Попытка принятия"}
SOURCES = {"client": "Android", "server": "Сервер"}
ALL_TRACES = "Все запросы"
STAGES = {
    "request_started": "Нажатие / начало запроса",
    "worker_queued": "Задание поставлено в очередь Android",
    "worker_started": "Запрос взят в работу Android",
    "http_started": "Начало HTTP-запроса",
    "http_response_received": "HTTP-ответ получен Android",
    "response_parsed": "Ответ разобран Android",
    "callback_received": "Ответ передан интерфейсу",
    "trip_screen_pending": "Экран поездки: ожидание данных",
    "trip_screen_ready": "Экран поездки готов",
    "response_shown": "Результат показан на экране",
    "command_resolved": "Команда разобрана, заказ определён",
    "action_applied": "Действие применено к демонстрационной поездке",
    "request_failed": "Ошибка запроса",
    "request_cancelled": "Запрос отменён до отправки",
    "response_discarded": "Устаревший ответ не применён",
    "http_failed": "Ошибка HTTP-обмена",
    "speech_requested": "Запрошена озвучка",
    "speech_started": "Озвучка началась",
    "speech_finished": "Озвучка завершилась",
    "http_received": "HTTP-запрос принят сервером",
    "http_response_ready": "HTTP-ответ сервера готов",
}
SERVER_STEPS = {
    "assistant_compute": "расчёт ответа помощника", "trip_snapshot": "снимок состояния поездки",
    "smart_reply_runtime": "обработка ответа на смарт-предложение", "accept_runtime": "принятие заказа",
    "complete_runtime": "завершение поездки", "skip_runtime": "перевод времени",
    "city_sync": "синхронизация города", "claim_commit": "сохранение принятого заказа",
    "projection_sync": "обновление проекции поездок",
    "speech_synthesis": "синтез озвучки",
}
FIELDS = {
    "order_id": "Заказ", "driver_id": "Водитель", "assigned_driver_id": "Назначенный водитель",
    "archive_driver_id": "Архивный водитель", "run_id": "Прогон", "status": "Состояние",
    "from_zone": "Район подачи А", "to_zone": "Район высадки Б",
    "accepted_price": "Принятая цена, ₽", "offered_price": "Принятая цена, ₽",
    "passenger_price": "Цена пассажира, ₽", "source_kind": "Источник поездки",
    "claimed_ts": "Принятие в симуляции", "replay_done_ts": "Высадка в симуляции",
    "accepted_at": "Начало поездки в симуляции", "completed_at": "Завершение поездки в симуляции",
    "accept_ts": "Принятие по CSV", "done_ts": "Высадка по CSV",
    "trip_distance_m": "Расстояние поездки, м", "trip_duration_s": "Поездка по CSV, с",
    "pickup_m": "Подача, м", "pickup_s": "Подача по CSV, с",
}


def log_path(row, run_id=""):
    """Freeze all three identity parts; never accidentally request another replay."""
    identity = {
        "order_id": str(row.get("order_id") or "").strip(),
        "run_id": str(row.get("run_id") or run_id or "").strip(),
        "driver_id": str(row.get("assigned_driver_id") or row.get("driver_id") or "").strip(),
    }
    if not all(identity.values()):
        raise ValueError("Не хватает номера заказа, водителя или прогона. Обновите сводку панели.")
    path = "trips/" + quote(identity["order_id"], safe="") + "/logs?" + urlencode(
        {"run_id": identity["run_id"], "driver_id": identity["driver_id"]}
    )
    return path, identity


def milliseconds(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return "—"
    return f"{value:,.1f}".rstrip("0").rstrip(".").replace(",", " ") + " мс"


def stage_label(stage, source=""):
    stage = str(stage or "—")
    if stage in STAGES:
        return STAGES[stage]
    if source == "server":
        for suffix, prefix in (("_started", "Начато: "), ("_finished", "Завершено: ")):
            if stage.endswith(suffix):
                name = stage[:-len(suffix)]
                return prefix + SERVER_STEPS.get(name, name)
    return stage


def _finite_time(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _client_delta(stages, finish_names, start_name="request_started"):
    starts = stages.get(start_name, [])
    if not starts:
        return None
    start = min(starts)
    finishes = [value for name in finish_names for value in stages.get(name, []) if value >= start]
    return min(finishes) - start if finishes else None


def trace_rows(events):
    """Group the returned receipt sequence; do not subtract wall clocks or mix sources."""
    traces = {}
    for event in events:
        trace = event.get("trace_id")
        if not trace:
            continue
        row = traces.setdefault(str(trace), {
            "trace_id": str(trace), "operations": [], "client": 0, "server": 0,
            "client_max": None, "server_max": None, "http_max": None, "client_stages": {},
        })
        operation = event.get("operation")
        if operation and operation not in row["operations"]:
            row["operations"].append(operation)
        source = event.get("source")
        if source in ("client", "server"):
            row[source] += 1
            duration = event.get("duration_ms")
            if _finite_time(duration):
                previous = row[source + "_max"]
                row[source + "_max"] = duration if previous is None else max(duration, previous)
            if source == "client":
                stage = event.get("stage")
                elapsed = event.get("elapsed_ms")
                if _finite_time(elapsed):
                    row["client_stages"].setdefault(stage, []).append(elapsed)
                if stage == "http_response_received" and _finite_time(duration):
                    previous = row["http_max"]
                    row["http_max"] = duration if previous is None else max(duration, previous)
    return [dict(row, operations=", ".join(row["operations"]),
                 client_duration=milliseconds(row["client_max"]),
                 queue_duration=milliseconds(_client_delta(row["client_stages"], ("worker_started",), "worker_queued")),
                 screen_duration=milliseconds(_client_delta(row["client_stages"], ("trip_screen_ready", "response_shown"))),
                 http_duration=milliseconds(row["http_max"]),
                 server_duration=milliseconds(row["server_max"])) for row in traces.values()]


def _value(value):
    if value is None:
        return "—"
    if isinstance(value, (dict, list, bool)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


class TripLogWindow(tk.Toplevel):
    """Independent diagnostic window with a fixed trip identity and refresh action."""

    def __init__(self, parent, request, selected):
        super().__init__(parent)
        self.request = request
        self.selected = dict(selected)
        self.data = {}
        self.events = []
        self.event_items = {}
        self.closed = False
        self.loading = False
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="trip-logs")
        self.results = queue.Queue()
        self.title("Поездка " + str(selected.get("order_id", "")) + " — логи")
        self.configure(bg=BG)
        self.geometry(f"{min(1200, self.winfo_screenwidth()-60)}x{min(850, self.winfo_screenheight()-80)}")
        self.minsize(min(850, self.winfo_screenwidth()-60), min(600, self.winfo_screenheight()-80))
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Destroy>", self._destroyed, add="+")
        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)
        top = ttk.Frame(body)
        top.pack(fill="x")
        ttk.Label(top, text="Поездка и задержки", font=("Segoe UI Semibold", 20)).pack(side="left")
        self.refresh_button = ttk.Button(top, text="Обновить логи", command=self.reload)
        self.refresh_button.pack(side="right")
        self.identity = ttk.Label(body, text="", wraplength=1100)
        self.identity.pack(anchor="w", pady=(8, 4))
        self.summary = ttk.Label(body, text="", foreground=MUTED, wraplength=1100)
        self.summary.pack(anchor="w", pady=(0, 6))
        self.notice = ttk.Label(body, text="", foreground=MUTED, wraplength=1100)
        self.notice.pack(anchor="w", pady=(0, 6))
        ttk.Label(body, text=(
            "Время лога — момент получения/сохранения сервером (UTC), а не фактический час события Android: "
            "события доставляются пакетами. elapsed и duration — реальные миллисекунды операции, не часы симуляции. "
            "Часы Android и сервера не вычитаются."
        ), foreground=MUTED, wraplength=1100).pack(anchor="w", pady=(0, 10))
        self.tabs = ttk.Notebook(body)
        self.tabs.pack(fill="both", expand=True)
        self.timeline_page, trace_page, attributes_page, raw_page = (ttk.Frame(self.tabs, padding=(0, 8)) for _ in range(4))
        for page, title in ((self.timeline_page, "События"), (trace_page, "Запросы / trace"),
                            (attributes_page, "Характеристики поездки"), (raw_page, "Все данные")):
            self.tabs.add(page, text=title)
        bar = ttk.Frame(self.timeline_page)
        bar.pack(fill="x", pady=(0, 8))
        ttk.Label(bar, text="Запрос:").pack(side="left")
        self.trace_filter = ttk.Combobox(bar, state="readonly", values=(ALL_TRACES,), width=64)
        self.trace_filter.set(ALL_TRACES)
        self.trace_filter.pack(side="left", padx=8)
        self.trace_filter.bind("<<ComboboxSelected>>", lambda event: self._render_events())
        self.event_count = ttk.Label(bar, text="", foreground=MUTED)
        self.event_count.pack(side="right")
        split = ttk.Panedwindow(self.timeline_page, orient="vertical")
        split.pack(fill="both", expand=True)
        event_area, detail_area = ttk.Frame(split), ttk.Frame(split)
        split.add(event_area, weight=3)
        split.add(detail_area, weight=1)
        self.event_table = self._table(event_area, (
            ("recorded_at", "Сохранено сервером UTC", 195), ("source_label", "Источник", 90),
            ("operation", "Операция", 130), ("stage_label", "Этап", 235),
            ("elapsed", "От начала операции", 150), ("duration", "Замер этапа", 130),
            ("status_code", "HTTP", 70), ("trace_id", "Trace ID", 265), ("detail", "Подробности", 260),
        ))
        self.event_table.bind("<<TreeviewSelect>>", lambda event: self._event_detail())
        self.event_table.bind("<Double-1>", lambda event: self._event_detail())
        self.event_table.bind("<Return>", lambda event: self._event_detail())
        ttk.Label(detail_area, text="Выбранное событие — все поля", foreground=MUTED).pack(anchor="w", pady=(8, 4))
        self.detail_text = self._text(detail_area, height=6)
        ttk.Label(trace_page, text=(
            "Очередь Android — от постановки задания (worker_queued) до запуска обработчика. "
            "Подготовка интерфейса перед постановкой не входит в очередь. До готового экрана — "
            "от начала запроса до показа результата. Эти интервалы считаются только по elapsed Android внутри "
            "одного trace. HTTP и сервер — отдельные максимальные замеры duration, не сумма этапов. "
            "Двойной щелчок или Enter — события запроса."
        ), foreground=MUTED, wraplength=1100).pack(anchor="w", pady=(0, 8))
        self.trace_table = self._table(trace_page, (
            ("trace_id", "Trace ID", 275), ("operations", "Операции", 180),
            ("queue_duration", "Очередь Android", 155), ("screen_duration", "До готового экрана", 160),
            ("client", "Событий Android", 120), ("server", "Событий сервера", 120),
            ("http_duration", "Макс. HTTP Android", 160), ("server_duration", "Макс. замер сервера", 160),
        ))
        self.trace_table.bind("<Double-1>", lambda event: self._open_trace())
        self.trace_table.bind("<Return>", lambda event: self._open_trace())
        self.attributes = self._table(attributes_page, (("field", "Параметр", 280), ("value", "Значение", 750)))
        self.raw_text = self._text(raw_page)
        self._show_trip(self.selected)
        self.poll_job = self.after(80, self._drain)
        self.reload()

    @staticmethod
    def _table(parent, columns):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        table = ttk.Treeview(frame, columns=[c[0] for c in columns], show="headings", selectmode="browse", height=10)
        for key, title, width in columns:
            table.heading(key, text=title)
            table.column(key, width=width, minwidth=65, stretch=True, anchor="w")
        ybar = ttk.Scrollbar(frame, orient="vertical", command=table.yview)
        xbar = ttk.Scrollbar(frame, orient="horizontal", command=table.xview)
        table.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
        table.grid(row=0, column=0, sticky="nsew")
        ybar.grid(row=0, column=1, sticky="ns")
        xbar.grid(row=1, column=0, sticky="ew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        return table

    @staticmethod
    def _text(parent, height=15):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        text = tk.Text(frame, wrap="word", bg=BG, fg=TEXT, insertbackground=TEXT,
                       relief="flat", font=("Consolas", 10), state="disabled", height=height)
        bar = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=bar.set)
        text.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")
        return text

    @staticmethod
    def _write(widget, value):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", value)
        widget.configure(state="disabled")

    def reload(self):
        if self.closed or self.loading:
            return
        self.loading = True
        self.refresh_button.configure(state="disabled")
        self.notice.configure(text="Получаем логи выбранной поездки…", foreground=MUTED)

        def fetch():
            try:
                self.results.put((self.request(), None))
            except Exception as error:
                self.results.put((None, str(error)))
        self.executor.submit(fetch)

    def _drain(self):
        if self.closed or not self.winfo_exists():
            return
        try:
            data, error = self.results.get_nowait()
        except queue.Empty:
            pass
        else:
            self.loading = False
            self.refresh_button.configure(state="normal")
            if error:
                self.notice.configure(text=("Логи не получены: " + error +
                    ". Проверьте соединение и версию сервера; ранее загруженные данные остаются снимком."), foreground=RED)
            else:
                try:
                    self._receive(data)
                except (TypeError, ValueError, KeyError) as error:
                    self.notice.configure(text="Неверный формат логов сервера: " + str(error), foreground=RED)
        self.poll_job = self.after(80, self._drain)

    def _show_trip(self, trip):
        state = str(trip.get("status") or "Нет данных")
        self.identity.configure(text=(f"Заказ {trip.get('order_id', '—')} · водитель {trip.get('driver_id') or trip.get('assigned_driver_id', '—')} · "
            f"{STATUS.get(state, state)} · район А {trip.get('from_zone', '—')} → Б {trip.get('to_zone', '—')}\n"
            f"Прогон: {trip.get('run_id', '—')}"))
        self.attributes.delete(*self.attributes.get_children())
        for key, value in trip.items():
            self.attributes.insert("", "end", values=(FIELDS.get(key, key) + f" ({key})", _value(value)))

    def _receive(self, data):
        if not isinstance(data, dict) or not isinstance(data.get("events"), list) or not isinstance(data.get("trip"), dict):
            raise ValueError("ожидались trip и список events")
        trip = dict(self.selected, **data["trip"])
        for key in ("order_id", "driver_id", "run_id"):
            if str(trip.get(key)) != str(self.selected.get(key)):
                raise ValueError("ответ относится к другой поездке: " + key)
        events = data["events"]
        if any(not isinstance(event, dict) for event in events):
            raise ValueError("неверная запись события")
        for event in events:
            for key in ("order_id", "driver_id", "run_id"):
                if key in event and str(event[key]) != str(self.selected[key]):
                    raise ValueError("событие относится к другой поездке: " + key)
        summary = data.get("summary") or {}
        if not isinstance(summary, dict):
            raise ValueError("неверная сводка событий")
        self.data, self.events = data, events
        self._show_trip(trip)
        measured_duration = summary.get("max_duration_ms") if any(event.get("duration_ms") is not None for event in events) else None
        measured_elapsed = summary.get("max_elapsed_ms") if events else None
        self.summary.configure(text=(f"Событий: {summary.get('event_count', len(events))} · Android: {summary.get('client_events', 0)} · "
            f"сервер: {summary.get('server_events', 0)} · запросов: {summary.get('trace_count', 0)}\n"
            f"Максимальный duration этапа: {milliseconds(measured_duration)} · "
            f"максимальная отметка elapsed отдельной операции: {milliseconds(measured_elapsed)}"))
        notice = ("Логов пока нет. Для старых версий APK и архивных поездок технические события могли не записываться; "
                  "прошлые задержки из CSV восстановить нельзя." if not events else "События показаны в порядке регистрации сервером.")
        if data.get("truncated"):
            notice += " Показана только последняя часть журнала; ранние этапы могут отсутствовать."
        self.notice.configure(text=notice, foreground=MUTED)
        traces = trace_rows(events)
        values = [ALL_TRACES] + [row["trace_id"] for row in traces]
        previous = self.trace_filter.get()
        self.trace_filter.configure(values=values)
        self.trace_filter.set(previous if previous in values else ALL_TRACES)
        self.trace_table.delete(*self.trace_table.get_children())
        for index, row in enumerate(traces):
            self.trace_table.insert("", "end", iid=str(index), values=tuple(row.get(key, "—") for key in self.trace_table["columns"]))
        self._render_events()
        self._write(self.raw_text, json.dumps(data, ensure_ascii=False, indent=2))

    def _render_events(self):
        selected = self.event_table.selection()
        previous = self.event_items.get(selected[0], {}).get("event_id") if selected else None
        self.event_table.delete(*self.event_table.get_children())
        self.event_items.clear()
        trace = self.trace_filter.get()
        for index, event in enumerate(self.events):
            if trace != ALL_TRACES and event.get("trace_id") != trace:
                continue
            row = dict(event, source_label=SOURCES.get(event.get("source"), event.get("source", "—")),
                       stage_label=stage_label(event.get("stage"), event.get("source")),
                       elapsed=milliseconds(event.get("elapsed_ms")), duration=milliseconds(event.get("duration_ms")))
            iid = str(index)
            self.event_table.insert("", "end", iid=iid, values=tuple(_value(row.get(key)) for key in self.event_table["columns"]))
            self.event_items[iid] = event
            if previous is not None and event.get("event_id") == previous:
                self.event_table.selection_set(iid)
        self.event_count.configure(text=f"Показано: {len(self.event_items)}")
        self._event_detail()

    def _event_detail(self):
        selected = self.event_table.selection()
        event = self.event_items.get(selected[0]) if selected else None
        self._write(self.detail_text, json.dumps(event, ensure_ascii=False, indent=2) if event else "Выберите событие в таблице: здесь появятся его параметры и подробности.")

    def _open_trace(self):
        selected = self.trace_table.selection()
        if selected:
            self.trace_filter.set(self.trace_table.set(selected[0], "trace_id"))
            self._render_events()
            self.tabs.select(self.timeline_page)

    def _destroyed(self, event):
        if event.widget is self and not self.closed:
            self._shutdown()

    def _shutdown(self):
        self.closed = True
        if getattr(self, "poll_job", None):
            try:
                self.after_cancel(self.poll_job)
            except tk.TclError:
                pass
        self.executor.shutdown(wait=False, cancel_futures=True)

    def close(self):
        if not self.closed:
            self._shutdown()
            self.destroy()
