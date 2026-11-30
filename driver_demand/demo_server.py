"""Run the Android demonstration using a persistent copy of the city archive."""

from __future__ import annotations

import argparse
from pathlib import Path
import secrets
import socket

import uvicorn

from .backend.demo_api import create_demo_app, prepare_demo_database
from .data import DataError
from .demo_assets import default_apk_path


def main():
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Сервер Android-демонстрации помощника водителя"
    )
    parser.add_argument(
        "--source-db", type=Path, default=root / "data/server/city-v1.sqlite3"
    )
    parser.add_argument(
        "--db", type=Path, default=root / "data/demo-server/city-demo.sqlite3"
    )
    parser.add_argument("--models", type=Path, default=root / "artifacts/city-v1")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--pairing-code", default=None)
    parser.add_argument(
        "--simulated-at",
        default=None,
        help="Начать новый прогон с этого времени внутри CSV; иначе продолжить сохранённый на паузе",
    )
    parser.add_argument("--apk", type=Path, default=default_apk_path(root))
    parser.add_argument(
        "--admin-key-file", type=Path, default=root / ".tools/demo-admin.key"
    )
    args = parser.parse_args()
    code = args.pairing_code or f"{secrets.randbelow(1_000_000):06d}"
    try:
        args.admin_key_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            with args.admin_key_file.open("x", encoding="utf-8") as stream:
                stream.write(secrets.token_urlsafe(48))
        except FileExistsError:
            pass
        admin_key = args.admin_key_file.read_text(encoding="utf-8").strip()
        database = prepare_demo_database(args.source_db, args.db)
        app = create_demo_app(
            database,
            args.models,
            code,
            apk_path=args.apk,
            replay=True,
            replay_at=args.simulated_at,
            admin_key=admin_key,
        )
    except (DataError, OSError) as exc:
        parser.exit(1, f"Ошибка запуска: {exc}\n")
    print("\nDriver AI — демонстрационный сервер", flush=True)
    print(f"База симулятора: {database}", flush=True)
    print(f"Учебное время: {app.state.demo.now()} (Asia/Yakutsk)", flush=True)
    print(f"Код подключения: {code}", flush=True)
    print(f"На этом компьютере: http://127.0.0.1:{args.port}", flush=True)
    try:
        addresses = sorted(
            {
                result[4][0]
                for result in socket.getaddrinfo(
                    socket.gethostname(), None, socket.AF_INET
                )
            }
        )
    except OSError:
        addresses = []
    for address in addresses:
        if not address.startswith("127."):
            print(
                f"Возможный адрес для телефона в той же сети: http://{address}:{args.port}",
                flush=True,
            )
    print(
        "Заказы, пассажиры и действия учебные. Исходный архив не изменяется.\n",
        flush=True,
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host=args.host, port=args.port, workers=1)
    )
    app.state.request_shutdown = lambda: setattr(server, "should_exit", True)
    server.run()


if __name__ == "__main__":
    main()
