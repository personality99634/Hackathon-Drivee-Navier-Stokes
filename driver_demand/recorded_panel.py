"""Independent operator tab for the causal, real-time recorded-shift server."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import queue
import secrets
import shutil
import socket
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from .trip_log_view import TripLogWindow, STATUS as TRIP_STATUS


class RecordedControlError(RuntimeError):
    pass


class RecordedController:
    """Never targets the city process, a saved PID, or an unauthenticated service."""

    def __init__(self, rootpath, port=8002):
        self.root = Path(rootpath).resolve()
        self.port = int(port)
        if not 1 <= self.port <= 65535 or self.port == 8000:
            raise RecordedControlError("Для записанной смены нужен отдельный порт, например 8002")
        self.base = f"http://127.0.0.1:{self.port}"
        self.tools = self.root / ".tools"
        self.tools.mkdir(parents=True, exist_ok=True)
        self.key_path = self.tools / "recorded-admin.key"
        try:
            with self.key_path.open("x", encoding="utf-8") as stream:
                stream.write(secrets.token_urlsafe(48))
        except FileExistsError:
            pass
        self.key = self.key_path.read_text(encoding="utf-8").strip()
        if len(self.key) < 32:
            raise RecordedControlError("Ключ recorded-admin.key должен содержать не менее 32 символов")
        self.config_path = self.tools / "recorded-panel.json"
        self.config = self._config(self.config_path)
        shared = self._config(self.tools / "server-panel.json")
        self.config["pairing_code"] = str(self.config.get("pairing_code") or shared.get("pairing_code")
                                          or f"{secrets.randbelow(1_000_000):06d}")
        self.process = None
        self.launched_at = None
        self.lock = threading.RLock()

    @staticmethod
    def _config(path):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def _request(self, path, body=None, timeout=3):
        request = Request(self.base + path,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers={"X-Admin-Key": self.key, "Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=timeout) as response:
                return json.loads(response.read())
        except HTTPError as exc:
            try:
                message = json.loads(exc.read()).get("detail", str(exc))
            except (ValueError, UnicodeError):
                message = str(exc)
            raise RecordedControlError(str(message)) from exc
        except (URLError, OSError, ValueError) as exc:
            raise RecordedControlError("Сервер записанной смены не отвечает: " + str(exc)) from exc

    def port_open(self):
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=.3):
                return True
        except OSError:
            return False

    def _verify(self):
        if self._request("/health").get("mode") != "recorded_shift":
            raise RecordedControlError(f"Порт {self.port} занят другим сервисом; он не изменён")
        value = self._request("/recorded/admin/state")
        server = value.get("server") or {}
        if server.get("project") and Path(server["project"]).resolve() != self.root:
            raise RecordedControlError("На этом порту работает сервер записи другого проекта; он не изменён")
        if server.get("pairing_code"):
            self.config["pairing_code"] = str(server["pairing_code"])
        if server.get("folder"):
            self.config["folder"] = str(server["folder"])
            recorded_id = (value.get("recording") or {}).get("shift_id")
            if recorded_id:
                self.config["shift_id"] = str(recorded_id)
        return value

    def _loading_state(self):
        return {"process_state": "starting", "ready": False,
                "server": {"folder": self.config.get("folder")},
                "recording": {"shift_id": self.config.get("shift_id")},
                "message": f"Подготовка архива и моделей · {int(time.monotonic() - self.launched_at)} с"}

    def _own_loading_error(self, error):
        return (self.process is not None and self.process.poll() is None
                and str(error).startswith("Сервер записанной смены не отвечает:"))

    def state(self):
        if self.port_open():
            try:
                value = self._verify()
            except RecordedControlError as exc:
                # The CLI reserves its socket before loading models/CSV, so
                # a listening port is not yet a ready HTTP application.
                if self._own_loading_error(exc):
                    return self._loading_state()
                raise
            return {"process_state": "running", **value}
        if self.process is not None and self.process.poll() is None:
            return self._loading_state()
        code = self.process.poll() if self.process is not None else None
        return {"process_state": "stopped", "ready": False,
                "message": f"Процесс завершился с кодом {code}; откройте журнал запуска" if code not in (0, None)
                else "Сервер записанной смены выключен"}

    def prepare(self, folder, shift_id=""):
        with self.lock:
            if self.port_open():
                raise RecordedControlError(f"Порт {self.port} занят. Работающий сервер не изменён")
            if self.process is not None and self.process.poll() is None:
                raise RecordedControlError("Подготовка уже выполняется")
            source = Path(folder).expanduser().resolve()
            for name in ("feed_snapshots", "smart_notifications", "orders", "zone_distances"):
                if not (source / (name + ".csv")).is_file():
                    raise RecordedControlError(f"В выбранной папке отсутствует {name}.csv")
            python = self.root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            if not python.is_file():
                raise RecordedControlError("Не найден Python проекта. Выполните scripts/Setup.ps1")
            command = [str(python), "-m", "driver_demand.recorded_server", "--folder", str(source),
                       "--port", str(self.port), "--pairing-code", self.config["pairing_code"],
                       "--admin-key-file", str(self.key_path)]
            if shift_id.strip():
                command.extend(("--shift-id", shift_id.strip()))
            self.config.update(folder=str(source), shift_id=shift_id.strip())
            self.config_path.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")
            environment = os.environ.copy()
            environment["PYTHONUTF8"] = "1"
            with (self.tools / "recorded-server.out.log").open("ab") as out, (self.tools / "recorded-server.err.log").open("ab") as err:
                self.process = subprocess.Popen(command, cwd=self.root, env=environment,
                    stdout=out, stderr=err, stdin=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.launched_at = time.monotonic()
            return self.state()

    def start(self):
        with self.lock:
            self._verify()
            self._request("/recorded/admin/start", {}, timeout=10)
            return self.state()

    def stop(self):
        with self.lock:
            if self.port_open():
                try:
                    self._verify()
                except RecordedControlError as exc:
                    if not self._own_loading_error(exc):
                        raise
                else:
                    self._request("/recorded/admin/shutdown", {}, timeout=10)
                    return {"process_state": "stopping", "ready": False, "message": "Сервер завершает работу…"}
            if self.process is not None and self.process.poll() is None:
                # Only our live Popen handle, never a PID persisted by another process.
                self.process.terminate()
                self.process.wait(timeout=10)
            return self.state()

    def logs(self):
        result = []
        for name in ("recorded-server.err.log", "recorded-server.out.log"):
            path = self.tools / name
            if path.is_file():
                with path.open("rb") as stream:
                    stream.seek(max(0, path.stat().st_size - 40000))
                    result.append(name + "\n" + stream.read().decode("utf-8", errors="replace"))
        return "\n\n".join(result) or "Журнал запуска пока пуст."

    def trip_logs(self, order_id, driver_id, run_id):
        """A fixed recorded-run identity; never fall back to the city service."""
        if not all(isinstance(value, str) and value for value in (order_id, driver_id, run_id)):
            raise RecordedControlError("Не хватает номера заказа, водителя или прогона")
        state = self._verify()
        simulation, recording = state.get("simulation") or {}, state.get("recording") or {}
        if simulation.get("run_id") != run_id or str(recording.get("driver_id") or simulation.get("driver_id")) != driver_id:
            raise RecordedControlError("Прогон или водитель изменился. Откройте поездку из текущего списка")
        return self._request("/recorded/admin/trips/" + quote(order_id, safe="") + "?" +
                             urlencode({"run_id": run_id}), timeout=20)

    def addresses(self):
        try:
            ips = sorted({item[4][0] for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
                          if not item[4][0].startswith("127.")})
        except OSError:
            ips = []
        return [f"http://{address}:{self.port}" for address in ips] or [self.base]


class RecordedPanel(ttk.Frame):
    """A separate process and polling loop; closing the panel leaves both servers running."""

    def __init__(self, parent, rootpath, on_change=None):
        super().__init__(parent, padding=(12, 16))
        self.controller = RecordedController(rootpath)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="recorded-panel")
        self.results = queue.Queue()
        self.busy = self.closed = False
        self.on_change = on_change
        self.current = {}
        self.trip_rows, self.trip_windows = {}, {}
        self.trip_run_id = None
        self.folder = tk.StringVar(value=self.controller.config.get("folder", str(self.controller.root / "final_shift")))
        self.shift = tk.StringVar(value=self.controller.config.get("shift_id", ""))
        self._build()
        self._timer = self.after(150, self._drain)
        self._poll_timer = self.after(350, self.refresh)
        self.bind("<Destroy>", self._destroyed, add="+")

    def _build(self):
        ttk.Label(self, text="Записанная смена · весь период CSV · реальное время 1×", font=("Segoe UI Semibold", 18)).pack(anchor="w")
        ttk.Label(self, text="Лента и уведомления воспроизводятся по CSV. Паузы и перемотки нет; действия водителя записываются отдельно.",
                  style="Muted.TLabel", wraplength=1100).pack(anchor="w", pady=(6, 14))
        form = ttk.Frame(self)
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="Папка с 4 CSV").grid(row=0, column=0, sticky="w", padx=(0, 12))
        self.folder_entry = ttk.Entry(form, textvariable=self.folder)
        self.folder_entry.grid(row=0, column=1, sticky="ew")
        self.choose_button = ttk.Button(form, text="Выбрать…", command=self._choose)
        self.choose_button.grid(row=0, column=2, padx=(8, 0))
        ttk.Label(form, text="ID смены").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.shift_entry = ttk.Entry(form, textvariable=self.shift, width=26)
        self.shift_entry.grid(row=1, column=1, sticky="w", pady=(8, 0))
        ttk.Label(form, text="Обязателен, если в папке несколько смен", style="Muted.TLabel").grid(row=1, column=2, sticky="w", padx=(8, 0), pady=(8, 0))
        controls = ttk.Frame(self)
        controls.pack(fill="x", pady=12)
        self.prepare_button = ttk.Button(controls, text="Подготовить сервер", command=self.prepare)
        self.prepare_button.pack(side="left")
        self.start_button = ttk.Button(controls, text="Начать прогон", style="Accent.TButton", command=self.start, state="disabled")
        self.start_button.pack(side="left", padx=8)
        self.stop_button = ttk.Button(controls, text="Выключить сервер", command=self.stop, state="disabled")
        self.stop_button.pack(side="left")
        ttk.Button(controls, text="Журнал запуска", command=self._logs).pack(side="right")
        self.run_label = ttk.Label(self, text=self.run_title(),
                                   font=("Segoe UI Semibold", 12), wraplength=1100)
        self.run_label.pack(anchor="w", pady=(0, 4))
        self.status_label = ttk.Label(self, text="Проверяем отдельный сервер…", wraplength=1100)
        self.status_label.pack(anchor="w")
        self.clock_label = ttk.Label(self, text="—", font=("Segoe UI Semibold", 26))
        self.clock_label.pack(anchor="w", pady=(12, 3))
        self.metrics = ttk.Label(self, text="", wraplength=1100)
        self.metrics.pack(anchor="w")
        self.readiness = ttk.Label(self, text="", style="Muted.TLabel", wraplength=1100)
        self.readiness.pack(anchor="w", pady=(6, 10))
        self.content_tabs = ttk.Notebook(self)
        self.content_tabs.pack(fill="both", expand=True)
        self.csv_page, self.trips_page = ttk.Frame(self.content_tabs), ttk.Frame(self.content_tabs, padding=(0, 6))
        self.content_tabs.add(self.csv_page, text="Лента и уведомления CSV")
        self.content_tabs.add(self.trips_page, text="Поездки и задержки")
        self.table = ttk.Treeview(self.csv_page, columns=("kind", "id", "route", "price", "pickup", "time"), show="headings", height=7)
        for key, title, width in (("kind", "Источник", 130), ("id", "Заказ", 100), ("route", "Районы А → Б", 160),
                                  ("price", "Цена, ₽", 100), ("pickup", "Подача, м", 110), ("time", "Время / остаток", 200)):
            self.table.heading(key, text=title)
            self.table.column(key, width=width, minwidth=70, anchor="w")
        self.table.pack(fill="both", expand=True)
        trip_bar = ttk.Frame(self.trips_page)
        trip_bar.pack(fill="x", pady=(0, 6))
        self.trip_summary = ttk.Label(trip_bar, text="Поездок пока нет", style="Muted.TLabel")
        self.trip_summary.pack(side="left", fill="x", expand=True)
        self.trip_detail_button = ttk.Button(trip_bar, text="Подробности / Логи", command=self.trip_detail, state="disabled")
        self.trip_detail_button.pack(side="right")
        ttk.Label(self.trips_page, text="Нажмите на поездку, чтобы увидеть этапы запроса и задержки Android / сервера. "
                  "Это действия водителя в текущем прогоне; исходные CSV не меняются.",
                  style="Muted.TLabel", wraplength=1100).pack(anchor="w", pady=(0, 6))
        trip_area = ttk.Frame(self.trips_page)
        trip_area.pack(fill="both", expand=True)
        self.trip_table = ttk.Treeview(trip_area, columns=("status", "id", "route", "price", "accepted", "completed"),
                                      show="headings", selectmode="browse", height=7)
        for key, title, width in (("status", "Состояние", 150), ("id", "Заказ", 100), ("route", "Районы А → Б", 130),
                                  ("price", "Принятая цена, ₽", 145), ("accepted", "Принят в прогоне", 190),
                                  ("completed", "Завершён в прогоне", 190)):
            self.trip_table.heading(key, text=title)
            self.trip_table.column(key, width=width, minwidth=70, anchor="w")
        trip_scroll = ttk.Scrollbar(trip_area, orient="vertical", command=self.trip_table.yview)
        self.trip_table.configure(yscrollcommand=trip_scroll.set)
        self.trip_table.pack(side="left", fill="both", expand=True)
        trip_scroll.pack(side="right", fill="y")
        self.trip_table.bind("<ButtonRelease-1>", self._trip_clicked)
        self.trip_table.bind("<Return>", lambda event: self.trip_detail())
        self.trip_table.bind("<<TreeviewSelect>>", lambda event: self._trip_buttons())
        self.connection = ttk.Label(self, text=f"Подключение Android: {', '.join(self.controller.addresses())} · код: {self.controller.config['pairing_code']}",
                                    style="Muted.TLabel", wraplength=1100)
        self.connection.pack(anchor="w", pady=(10, 4))
        log_row = ttk.Frame(self)
        log_row.pack(fill="x")
        self.log_label = ttk.Label(log_row, text="log.csv появится после начала запуска", wraplength=800)
        self.log_label.pack(side="left", fill="x", expand=True)
        self.export_button = ttk.Button(log_row, text="Сохранить log.csv…", command=self._export, state="disabled")
        self.export_button.pack(side="right")

    def _choose(self):
        folder = filedialog.askdirectory(parent=self, title="Папка записанной смены", initialdir=self.folder.get())
        if folder:
            self.folder.set(folder)

    def prepare(self):
        if self.closed or self.busy:
            return
        folder, shift = self.folder.get().strip(), self.shift.get().strip()
        self.run_label.configure(text=self.run_title({}))
        self._submit(lambda: self.controller.prepare(folder, shift))

    def start(self):
        self._submit(self.controller.start)

    def stop(self):
        self._submit(self.controller.stop)

    def _notify(self, error=""):
        if self.on_change is not None and not self.closed:
            self.on_change(self.current, self.busy, error)

    def _submit(self, operation):
        if self.closed or self.busy:
            return
        self.busy = True
        self._buttons()
        self._notify()
        def work():
            try:
                self.results.put((operation(), None))
            except Exception as exc:
                self.results.put((None, str(exc)))
        self.executor.submit(work)

    def refresh(self):
        if self.closed:
            return
        # A manual refresh must not create another permanent polling chain.
        if getattr(self, "_poll_timer", None):
            self.after_cancel(self._poll_timer)
        self.refresh_once()
        self._poll_timer = self.after(1000, self.refresh)

    def refresh_once(self):
        self._submit(self.controller.state)

    def _drain(self):
        if self.closed:
            return
        try:
            value, error = self.results.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            if error:
                self.current = {"process_state": "stopped" if self.current.get("process_state") == "stopped" else "unavailable", "ready": False}
                self.run_label.configure(text=self.run_title(self.current))
                self.status_label.configure(text=error)
                self._render_trips(self.current)
                self._buttons()
            else:
                self.current = value
                self._render(value)
            self._notify(error or "")
        self._timer = self.after(150, self._drain)

    @staticmethod
    def _state_text(value):
        if isinstance(value, dict):
            if value.get("error"):
                return str(value["error"])
            if "ready" in value:
                return "готово" if value["ready"] else "подготовка"
            if value.get("max_train_ts"):
                return "готово · обучение до " + str(value["max_train_ts"])
            return str(value.get("status") or value.get("state") or "—")
        return str(value or "—")

    def run_title(self, state=None):
        """Use the loaded recording when available; the run ID exists only after start."""
        state = self.current if state is None else state
        simulation, recording = state.get("simulation") or {}, state.get("recording") or {}
        source_folder = (state.get("server") or {}).get("folder")
        folder = str(source_folder or self.folder.get().strip())
        name = (Path(folder).name or folder) if folder else "папка не выбрана"
        shift = recording.get("shift_id") or simulation.get("shift_id")
        if not shift and not source_folder:
            shift = self.shift.get().strip()
        title = f"Прогон: {name} · " + (f"смена №{shift}" if shift else "смена определяется по CSV")
        if simulation.get("run_id"):
            title += " · ID: " + str(simulation["run_id"])
        return title

    def _render(self, state):
        simulation = state.get("simulation") or {}
        recording = state.get("recording") or {}
        source_folder = (state.get("server") or {}).get("folder")
        if source_folder:
            self.folder.set(str(source_folder))
            self.shift.set(str(recording.get("shift_id") or ""))
        self.run_label.configure(text=self.run_title(state))
        status = simulation.get("status", "idle")
        labels = {"idle": "Готово к запуску", "running": "Воспроизведение идёт", "finished": "Запись завершена. Для нового запуска выключите и снова подготовьте сервер записи."}
        message = state.get("error") or state.get("message") or (labels.get(status, status) if state.get("ready") else "Подготовка моделей и архива…")
        self.status_label.configure(text=message)
        self.clock_label.configure(text=str(simulation.get("simulated_at") or recording.get("source_start") or "—"))
        feed = simulation.get("feed") or {}
        orders, notices = feed.get("orders") or [], simulation.get("notifications") or []
        clients = state.get("clients") or []
        count = len(clients) if isinstance(clients, (list, dict)) else clients
        duration = simulation.get("duration_seconds", recording.get("duration_seconds"))
        total = f"{duration:g}" if isinstance(duration, (int, float)) else "—"
        self.metrics.configure(text=f"Смена: {recording.get('shift_id', simulation.get('shift_id', '—'))} · водитель: {recording.get('driver_id', simulation.get('driver_id', '—'))} · район: {simulation.get('driver_zone') or '—'}\n"
            f"Лента: {len(orders)} · уведомления: {len(notices)} · подключений: {count} · прошло: {simulation.get('elapsed_seconds', 0):g} / {total} с\n"
            f"Период: {simulation.get('start_at') or recording.get('source_start') or '—'} → {simulation.get('end_at') or recording.get('end_at') or '—'}")
        self.readiness.configure(text="Модель: " + self._state_text(state.get("model")) + " · голос: " + self._state_text(state.get("voice")) + " · озвучка: " + self._state_text(state.get("tts")))
        self.table.delete(*self.table.get_children())
        for order in orders:
            self.table.insert("", "end", values=("Лента", order.get("order_id"), f"{order.get('from_zone')} → {order.get('to_zone')}",
                order.get("passenger_price"), order.get("pickup_m"), feed.get("ts")))
        for notice in notices:
            order = notice.get("order") or {}
            self.table.insert("", "end", values=("Уведомление", notice.get("order_id"), f"{order.get('from_zone')} → {order.get('to_zone')}",
                notice.get("price"), notice.get("pickup_m"), f"Осталось {notice.get('remaining_seconds', 0):g} с"))
        self._render_trips(state)
        self.log_label.configure(text=state.get("log_path") or "log.csv появится после начала запуска")
        code = (state.get("server") or {}).get("pairing_code") or self.controller.config["pairing_code"]
        self.connection.configure(text=f"Подключение Android: {', '.join(self.controller.addresses())} · код: {code} · водитель из CSV")
        self._buttons()

    def _render_trips(self, state):
        simulation, recording = state.get("simulation") or {}, state.get("recording") or {}
        run_id = simulation.get("run_id")
        driver_id = str(recording.get("driver_id") or simulation.get("driver_id") or "")
        if run_id != self.trip_run_id:
            for window in list(self.trip_windows.values()):
                window.close()
            self.trip_windows.clear()
            self.trip_run_id = run_id
        selected = self.trip_table.selection()
        selected_id = selected[0] if selected else None
        self.trip_table.delete(*self.trip_table.get_children())
        self.trip_rows.clear()
        ledger = state.get("trips") or {}
        sources = [(ledger.get("active_order"), "accepted"), (ledger.get("queued_order"), "queued")]
        sources.extend((row, "completed") for row in reversed(ledger.get("completed_orders") or []))
        counts = {"accepted": 0, "queued": 0, "completed": 0}
        if run_id and driver_id:
            for row, status in sources:
                if not isinstance(row, dict) or not row.get("order_id"):
                    continue
                if row.get("run_id") not in (None, run_id) or str(row.get("assigned_driver_id") or row.get("driver_id") or driver_id) != driver_id:
                    continue
                order_id = str(row["order_id"])
                if order_id in self.trip_rows:
                    continue
                value = dict(row, order_id=order_id, driver_id=driver_id, run_id=run_id, status=status,
                             accepted_at=row.get("accepted_ts") or row.get("claimed_ts"), completed_at=row.get("done_ts"))
                # The shared viewer labels done_ts as an archival CSV outcome;
                # explicit demo completion uses its neutral completed_at field.
                value.pop("done_ts", None)
                self.trip_rows[order_id] = value
                counts[status] += 1
                self.trip_table.insert("", "end", iid=order_id, values=(TRIP_STATUS[status], order_id,
                    f"{row.get('from_zone', '—')} → {row.get('to_zone', '—')}",
                    row.get("accepted_price", row.get("offered_price", "—")), value["accepted_at"] or "—", value["completed_at"] or "—"))
        if selected_id in self.trip_rows:
            self.trip_table.selection_set(selected_id)
        self.trip_summary.configure(text=f"В поездке: {counts['accepted']} · следующий: {counts['queued']} · завершено: {counts['completed']}")
        self._trip_buttons()

    def _trip_buttons(self):
        selected = self.trip_table.selection()
        self.trip_detail_button.configure(state="normal" if selected and selected[0] in self.trip_rows else "disabled")

    def _trip_clicked(self, event):
        row_id = self.trip_table.identify_row(event.y)
        if row_id in self.trip_rows:
            self.trip_table.selection_set(row_id)
            return self.trip_detail()

    def trip_detail(self):
        selected = self.trip_table.selection()
        row = self.trip_rows.get(selected[0]) if selected else None
        if not row:
            return None
        identity = (row["run_id"], row["driver_id"], row["order_id"])
        previous = self.trip_windows.get(identity)
        if previous is not None and not previous.closed and previous.winfo_exists():
            previous.lift()
            return previous
        run_id, driver_id, order_id = identity
        window = TripLogWindow(self.winfo_toplevel(),
            lambda: self.controller.trip_logs(order_id, driver_id, run_id), dict(row))
        self.trip_windows[identity] = window
        return window

    def _buttons(self):
        process = self.current.get("process_state")
        stopped = process == "stopped"
        status = (self.current.get("simulation") or {}).get("status", "idle")
        editable = stopped and not self.busy
        for item in (self.folder_entry, self.shift_entry, self.choose_button, self.prepare_button):
            item.configure(state="normal" if editable else "disabled")
        self.start_button.configure(text="Запуск завершён" if status == "finished" else "Начать прогон",
            state="normal" if self.current.get("ready") and status == "idle" and not self.busy else "disabled")
        self.stop_button.configure(state="normal" if process in {"starting", "running"} and not self.busy else "disabled")
        self.export_button.configure(state="normal" if self.current.get("log_path") else "disabled")

    def _export(self):
        source = self.current.get("log_path")
        if not source or not Path(source).is_file():
            messagebox.showerror("Журнал недоступен", "Файл log.csv ещё не создан", parent=self)
            return
        target = filedialog.asksaveasfilename(parent=self, title="Сохранить журнал реплик", initialfile="log.csv",
            defaultextension=".csv", filetypes=[("CSV", "*.csv")])
        if target:
            try:
                if Path(source).resolve() != Path(target).resolve():
                    shutil.copyfile(source, target)
            except OSError as exc:
                messagebox.showerror("Не удалось сохранить", str(exc), parent=self)

    def _logs(self):
        window = tk.Toplevel(self)
        window.title("Записанная смена — журнал запуска")
        window.geometry("900x540")
        view = tk.Text(window, wrap="word", background="#111824", foreground="#eef3fa")
        view.pack(fill="both", expand=True)
        view.insert("1.0", self.controller.logs())
        view.configure(state="disabled")

    def _destroyed(self, event):
        if event.widget is self:
            self.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        for window in list(self.trip_windows.values()):
            window.close()
        self.trip_windows.clear()
        self.after_cancel(self._timer)
        self.after_cancel(self._poll_timer)
        self.executor.shutdown(wait=False, cancel_futures=True)
