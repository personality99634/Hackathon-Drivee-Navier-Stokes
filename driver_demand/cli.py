from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from .data import DataError


def main():
    parser = argparse.ArgumentParser(
        description="Нейросетевой прогноз спроса по районам"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser(
        "demo-data", help="Создать синтетические данные для проверки"
    )
    demo.add_argument("--output", default="data/demo")
    demo.add_argument("--days", type=int, default=35)
    demo.add_argument("--zones", type=int, default=6)
    demo.add_argument("--seed", type=int, default=42)
    train_parser = commands.add_parser(
        "train", help="Обучить модель и оценить на будущем периоде"
    )
    train_parser.add_argument("--data", required=True)
    train_parser.add_argument("--output", default="artifacts/model")
    train_parser.add_argument("--epochs", type=int, default=40)
    train_parser.add_argument("--batch-size", type=int, default=512)
    train_parser.add_argument("--hidden", type=int, default=64)
    train_parser.add_argument("--timezone", default="Asia/Yakutsk")
    train_parser.add_argument("--seed", type=int, default=42)
    predict = commands.add_parser("predict", help="Прогноз и текст для озвучивания")
    predict.add_argument("--model", required=True)
    predict.add_argument("--text", default="Где ожидается спрос на ближайшие 60 минут?")
    predict.add_argument("--as-of")
    predict.add_argument("--observations")
    predict.add_argument("--driver-id")
    predict.add_argument("--top-k", type=int, default=3)
    predict.add_argument(
        "--method", choices=["neural", "seasonal_baseline"], default="neural"
    )
    predict.add_argument("--json-output")
    predict.add_argument(
        "--wav", help="Создать WAV через установленный русский голос Windows"
    )
    serve = commands.add_parser("serve", help="Запустить локальный HTTP API")
    serve.add_argument("--model", required=True)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    import_parser = commands.add_parser(
        "import-city", help="Импорт всех заказов города в постоянное хранилище"
    )
    import_parser.add_argument("--data", required=True)
    import_parser.add_argument("--db", default="data/server/city-v1.sqlite3")
    city_train = commands.add_parser(
        "train-city", help="Обучить общие модели спроса и принятия ставок"
    )
    city_train.add_argument("--db", default="data/server/city-v1.sqlite3")
    city_train.add_argument("--output", default="artifacts/city-v1")
    city_train.add_argument("--epochs", type=int, default=20)
    city_train.add_argument("--pricing-epochs", type=int, default=15)
    backend = commands.add_parser("serve-city", help="Сервер для множества водителей")
    backend.add_argument("--db", default="data/server/city-v1.sqlite3")
    backend.add_argument("--models", default="artifacts/city-v1")
    backend.add_argument("--host", default="127.0.0.1")
    backend.add_argument("--port", type=int, default=8000)
    backend.add_argument("--timezone", default="Asia/Yakutsk")
    backend.add_argument("--admin-key-env", default="DRIVER_ADMIN_KEY")
    args = parser.parse_args()
    try:
        if args.command == "demo-data":
            from .demo import generate

            generate(args.output, days=args.days, zones=args.zones, seed=args.seed)
            print(f"Демонстрационные данные: {args.output}")
        elif args.command == "train":
            from .training import TrainConfig, train

            config = TrainConfig(
                epochs=args.epochs,
                batch_size=args.batch_size,
                hidden=args.hidden,
                timezone=args.timezone,
                seed=args.seed,
            )
            report = train(args.data, args.output, config)
            print(
                json.dumps(
                    {
                        "model": str(Path(args.output) / "model.pt"),
                        "metrics": report["metrics"],
                        "warnings": report["warnings"],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        elif args.command == "predict":
            from .observations import Observations
            from .predictor import Predictor

            view = (
                Observations.from_directory(args.observations)
                if args.observations
                else None
            )
            result = Predictor(args.model).forecast(
                text=args.text,
                as_of=args.as_of,
                observations=view,
                driver_id=args.driver_id,
                top_k=args.top_k,
                method=args.method,
            )
            payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
            if args.json_output:
                path = Path(args.json_output)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(payload, encoding="utf-8")
            print(payload)
            if args.wav:
                from .speech import synthesize

                print(
                    f"WAV: {synthesize(result['speech_text'], args.wav)}",
                    file=sys.stderr,
                )
        elif args.command == "import-city":
            from .backend.importer import import_city

            import_city(args.data, args.db)
        elif args.command == "train-city":
            from .backend.city_model import train_city
            from .backend.pricing import train_pricing

            train_city(args.db, args.output, args.epochs)
            train_pricing(args.db, args.output, args.pricing_epochs)
        elif args.command == "serve-city":
            import uvicorn
            from .backend.api import create_backend

            app = create_backend(
                args.db, args.models, os.environ.get(args.admin_key_env), args.timezone
            )
            uvicorn.run(app, host=args.host, port=args.port)
        else:
            import uvicorn
            from .api import create_app

            uvicorn.run(create_app(args.model), host=args.host, port=args.port)
    except (DataError, OSError) as exc:
        parser.exit(2, f"Ошибка: {exc}\n")
