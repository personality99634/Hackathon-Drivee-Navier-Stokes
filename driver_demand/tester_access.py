"""Start/stop a temporary HTTPS tunnel without restarting the model server."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / ".tools/tester-access"
GATEWAY_PORT = 8788
BASE = f"http://127.0.0.1:{GATEWAY_PORT}"


def read_config():
    return json.loads((FOLDER / "config.json").read_text(encoding="utf-8"))


def local_control(action, config, method="GET"):
    request = Request(
        BASE + "/__local/" + action,
        method=method,
        headers={"X-Tester-Control": config["control_key"]},
    )
    with urlopen(request, timeout=3) as response:
        return json.loads(response.read())


def port_open():
    try:
        with socket.create_connection(("127.0.0.1", GATEWAY_PORT), timeout=0.5):
            return True
    except OSError:
        return False


def prepare():
    from .server_control import ServerController

    server = ServerController(ROOT)
    status = server.status()
    if status["state"] != "running":
        raise RuntimeError("Сначала включите основной сервер в Server Panel.cmd")
    FOLDER.mkdir(parents=True, exist_ok=True)
    path = FOLDER / "config.json"
    if path.is_file():
        config = read_config()
    else:
        config = {
            "upstream": server.base,
            "upstream_pairing_code": "",
            "control_key": secrets.token_urlsafe(48),
            "testers": {
                driver: {"code": secrets.token_hex(10)} for driver in ("23358", "23359")
            },
        }
    config["upstream_pairing_code"] = status["snapshot"]["server"]["pairing_code"]
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    return config


def write_status(state, **kwargs):
    value = {"state": state, **kwargs}
    temp = FOLDER / "status.tmp"
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(FOLDER / "status.json")


def serve():
    import uvicorn
    from .tester_gateway import create_gateway

    config = read_config()
    binary = ROOT / ".tools/cloudflared/cloudflared.exe"
    if not binary.is_file():
        raise RuntimeError("Не найден .tools/cloudflared/cloudflared.exe")
    if port_open():
        raise RuntimeError("Порт внешнего доступа уже занят; второй процесс не запущен")
    server = None
    app = create_gateway(
        config,
        FOLDER / "sessions.sqlite3",
        stop_callback=lambda: setattr(server, "should_exit", True),
    )
    # Forwarded headers are not trusted at this local control boundary.
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=GATEWAY_PORT,
            proxy_headers=False,
            access_log=False,
            log_level="warning",
        )
    )
    thread = threading.Thread(target=server.run, name="tester-gateway", daemon=True)
    cloud = None
    thread.start()
    write_status("starting", pid=os.getpid())
    try:
        deadline = time.monotonic() + 15
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.1)
        if not server.started:
            raise RuntimeError("Не удалось запустить шлюз тестирования")
        log_path = FOLDER / "cloudflared.log"
        command = [
            str(binary),
            "tunnel",
            "--no-autoupdate",
            "--protocol",
            "http2",
            "--edge-ip-version",
            "4",
            "--metrics",
            "127.0.0.1:8789",
            "--url",
            BASE,
        ]
        with log_path.open("wb") as log:
            cloud = subprocess.Popen(
                command,
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            url = None
            deadline = time.monotonic() + 120
            while thread.is_alive() and not server.should_exit:
                if cloud.poll() is not None:
                    raise RuntimeError(
                        "Cloudflare Tunnel завершился; подробности в .tools/tester-access/cloudflared.log"
                    )
                if not url:
                    text = log_path.read_text(encoding="utf-8", errors="replace")
                    match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", text)
                    if match:
                        url = match.group(0)
                        write_status(
                            "running",
                            pid=os.getpid(),
                            tunnel_pid=cloud.pid,
                            url=url,
                            created_at=time.time(),
                        )
                        instructions = [
                            "Driver AI — доступ тестеров",
                            "",
                            "Адрес сервера: " + url,
                            "APK: " + url + "/demo/app.apk",
                            "",
                            *[
                                f"Водитель {driver}: код {item['code']}"
                                for driver, item in config["testers"].items()
                            ],
                            "",
                            "В Android-приложении откройте подключение и введите адрес, номер и персональный код.",
                            "Компьютер и сервер должны оставаться включёнными. Время симуляции общее.",
                            "После перезапуска внешнего доступа адрес изменится; коды сохранятся.",
                            "Остановка: .venv\\Scripts\\python.exe -m driver_demand.tester_access stop",
                        ]
                        (FOLDER / "testers.txt").write_text(
                            "\n".join(instructions), encoding="utf-8"
                        )
                    elif time.monotonic() > deadline:
                        raise RuntimeError(
                            "Cloudflare не выдал адрес; проверьте журнал туннеля"
                        )
                time.sleep(0.5)
    except Exception as exc:
        write_status("error", message=str(exc))
        raise
    finally:
        server.should_exit = True
        # Terminate only the process we own, never a PID recovered from disk.
        if cloud and cloud.poll() is None:
            cloud.terminate()
            try:
                cloud.wait(timeout=10)
            except subprocess.TimeoutExpired:
                cloud.kill()
        thread.join(timeout=10)
        previous = json.loads((FOLDER / "status.json").read_text(encoding="utf-8"))
        if previous["state"] != "error":
            write_status("stopped")


def start():
    if port_open():
        config = read_config()
        local_control("status", config)
        show()
        return
    config = prepare()
    if not (ROOT / ".tools/cloudflared/cloudflared.exe").is_file():
        raise RuntimeError("Сначала установите cloudflared в .tools/cloudflared/")
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    write_status("starting")
    with (FOLDER / "gateway.out.log").open("ab") as out, (
        FOLDER / "gateway.err.log"
    ).open("ab") as err:
        process = subprocess.Popen(
            [
                str(ROOT / ".venv/Scripts/pythonw.exe"),
                "-m",
                "driver_demand.tester_access",
                "serve",
            ],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    deadline = time.monotonic() + 140
    while time.monotonic() < deadline:
        state = json.loads((FOLDER / "status.json").read_text(encoding="utf-8"))
        if state["state"] == "running":
            local_control("status", config)
            show()
            return
        if state["state"] == "error" or process.poll() is not None:
            raise RuntimeError(
                state.get(
                    "message",
                    "Шлюз завершился; см. .tools/tester-access/gateway.err.log",
                )
            )
        time.sleep(0.5)
    raise RuntimeError("Ожидание адреса истекло; проверьте status и журналы")


def stop():
    if not (FOLDER / "config.json").is_file():
        print("Внешний доступ уже выключен.")
        return
    config = read_config()
    if not port_open():
        write_status("stopped")
        print("Внешний доступ уже выключен.")
        return
    local_control("stop", config, "POST")
    deadline = time.monotonic() + 20
    while port_open() and time.monotonic() < deadline:
        time.sleep(0.25)
    if port_open():
        raise RuntimeError("Шлюз ещё останавливается; см. журналы")
    print("Внешний доступ выключен. Основной сервер продолжает работать.")


def show():
    if not (FOLDER / "config.json").is_file():
        print("Внешний доступ выключен.")
        return
    config = read_config()
    if not port_open():
        print("Внешний доступ выключен.")
        return
    local_control("status", config)
    state = json.loads((FOLDER / "status.json").read_text(encoding="utf-8"))
    if state["state"] != "running":
        print(json.dumps(state, ensure_ascii=False))
        return
    print((FOLDER / "testers.txt").read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(
        description="Временный HTTPS-доступ тестеров к Android-прототипу"
    )
    parser.add_argument(
        "action",
        choices=("start", "stop", "status", "serve"),
        nargs="?",
        default="start",
    )
    args = parser.parse_args()
    try:
        {"start": start, "stop": stop, "status": show, "serve": serve}[args.action]()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
