"""Small, independent controller for the local demo process (stdlib only)."""

from __future__ import annotations

import json
from datetime import datetime
import os
from pathlib import Path
import secrets
import socket
import subprocess
from threading import RLock
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .demo_assets import default_apk_path


class ControlError(RuntimeError):
    pass


class ServerController:
    def __init__(self, root=None, port=8000, database=None):
        self.root = Path(root or Path(__file__).resolve().parents[1]).resolve()
        self.tools = self.root / ".tools"
        self.tools.mkdir(parents=True, exist_ok=True)
        self.port = port
        self.database = Path(
            database or self.root / "data/demo-server/city-demo.sqlite3"
        ).resolve()
        suffix = "" if port == 8000 else f"-{port}"
        self.log_prefix = "demo-server" + suffix
        self.pid_path = self.tools / (self.log_prefix + ".pid")
        self.base = f"http://127.0.0.1:{port}"
        self.process = None
        self.launch_time = None
        self.lock = RLock()
        self.config_path = self.tools / ("server-panel" + suffix + ".json")
        self.config = {"port": port}
        if self.config_path.is_file():
            self.config.update(json.loads(self.config_path.read_text(encoding="utf-8")))
        if not self.config.get("pairing_code"):
            self.config["pairing_code"] = f"{secrets.randbelow(1_000_000):06d}"
        self.config["port"] = port
        self.key_path = self.tools / "demo-admin.key"
        try:
            with self.key_path.open("x", encoding="utf-8") as stream:
                stream.write(secrets.token_urlsafe(48))
        except FileExistsError:
            pass
        self.key = self.key_path.read_text(encoding="utf-8").strip()
        self._addresses = None

    def api(self, path, body=None, timeout=15):
        request = Request(
            self.base + "/demo/admin/" + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"X-Demo-Admin-Key": self.key, "Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=timeout) as response:
                return json.loads(response.read())
        except HTTPError as exc:
            try:
                detail = json.loads(exc.read()).get("detail", str(exc))
            except (ValueError, UnicodeError):
                detail = str(exc)
            raise ControlError(str(detail)) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise ControlError(
                "Сервер не отвечает: "
                + str(exc.reason if isinstance(exc, URLError) else exc)
            ) from exc

    def port_open(self):
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                return True
        except OSError:
            return False

    def _external_starting(self):
        """Recognize a still-loading launcher after reopening the panel.

        Match both executable and creation time, so a stale/reused PID does
        not disable controls or target a different process. Read-only query.
        """
        if os.name != "nt" or not self.pid_path.is_file():
            return False
        try:
            pid = int(self.pid_path.read_text(encoding="utf-8-sig").strip())
            script = (
                f"$p=Get-Process -Id {pid} -ErrorAction SilentlyContinue; "
                'if($p){@{path=$p.Path;started=$p.StartTime.ToUniversalTime().ToString("o")}|ConvertTo-Json -Compress}'
            )
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            info = json.loads(result.stdout)
            expected = self.root / ".venv/Scripts/python.exe"
            started = datetime.fromisoformat(
                info["started"].replace("Z", "+00:00")
            ).timestamp()
            return (
                Path(info["path"]).resolve() == expected.resolve()
                and abs(started - self.pid_path.stat().st_mtime) < 30
            )
        except (ValueError, OSError, TypeError, KeyError, subprocess.TimeoutExpired):
            return False

    def status(self):
        if self.port_open():
            try:
                snapshot = self.api("snapshot")
                if Path(snapshot["server"]["project"]).resolve() != self.root:
                    raise ControlError("На этом порту работает сервер другого проекта")
                if Path(snapshot["server"]["database"]).resolve() != self.database:
                    raise ControlError(
                        "На этом порту работает сервер с другой базой симуляции"
                    )
                self.config["pairing_code"] = snapshot["server"]["pairing_code"]
                return {"state": "running", "snapshot": snapshot}
            except ControlError as exc:
                return {"state": "unavailable", "message": str(exc)}
        if self.process is not None and self.process.poll() is None:
            elapsed = round(time.monotonic() - self.launch_time)
            return {
                "state": "starting",
                "message": f"Загрузка моделей и базы · {elapsed} с",
            }
        if self._external_starting():
            return {
                "state": "starting",
                "message": "Сервер уже запускается · ожидаем загрузку моделей и базы",
            }
        code = self.process.returncode if self.process is not None else None
        return {
            "state": "stopped",
            "message": (
                f"Процесс завершился с кодом {code}; см. журнал"
                if code not in (None, 0)
                else "Сервер выключен"
            ),
        }

    def start(self):
        with self.lock:
            if self.port_open():
                raise ControlError(
                    f"Порт {self.port} уже занят. Работающий процесс не изменён."
                )
            if self.process is not None and self.process.poll() is None:
                return
            if self._external_starting():
                raise ControlError(
                    "Запуск сервера уже выполняется. Дождитесь загрузки моделей."
                )
            python = self.root / ".venv/Scripts/python.exe"
            if not python.is_file():
                raise ControlError("Не найден Python проекта: " + str(python))
            self.config_path.write_text(
                json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            command = [
                str(python),
                "-m",
                "driver_demand.demo_server",
                "--host",
                "0.0.0.0",
                "--port",
                str(self.port),
                "--pairing-code",
                self.config["pairing_code"],
                "--admin-key-file",
                str(self.key_path),
                "--db",
                str(self.database),
                "--apk",
                str(default_apk_path(self.root)),
            ]
            with (self.tools / (self.log_prefix + ".out.log")).open("ab") as out, (
                self.tools / (self.log_prefix + ".err.log")
            ).open("ab") as err:
                self.process = subprocess.Popen(
                    command,
                    cwd=self.root,
                    env=env,
                    stdout=out,
                    stderr=err,
                    stdin=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            self.launch_time = time.monotonic()
            self.pid_path.write_text(str(self.process.pid), encoding="ascii")

    def stop(self):
        with self.lock:
            # The authenticated endpoint stops its own Uvicorn instance after
            # flushing the replay clock. Never kill a PID read from a file.
            self.api("shutdown", {}, timeout=30)
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                if not self.port_open():
                    return
                time.sleep(0.2)
            raise ControlError(
                "Остановка запрошена, но сервер ещё завершает работу. Проверьте журнал."
            )

    def addresses(self):
        if self._addresses is None:
            try:
                ips = sorted(
                    {
                        r[4][0]
                        for r in socket.getaddrinfo(
                            socket.gethostname(), None, socket.AF_INET
                        )
                        if not r[4][0].startswith("127.")
                    }
                )
            except OSError:
                ips = []
            self._addresses = [f"http://{ip}:{self.port}" for ip in ips]
        return self._addresses

    def logs(self, byte_limit=40000):
        result = []
        for name in (self.log_prefix + ".err.log", self.log_prefix + ".out.log"):
            path = self.tools / name
            if not path.is_file():
                continue
            with path.open("rb") as stream:
                stream.seek(max(0, path.stat().st_size - byte_limit))
                text = stream.read().decode("utf-8", errors="replace")
            result.append(name + "\n" + text)
        return "\n\n".join(result)
