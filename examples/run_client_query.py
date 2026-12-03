"""Save a reproducible client request, processing trace, response and optional WAV in runs/."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
from functools import wraps
import json
import math
from pathlib import Path
import secrets
import sqlite3
import tempfile
import time

import pandas as pd
from fastapi.testclient import TestClient

from driver_demand.backend.api import create_backend
from driver_demand.data import SLOT, identifier, timestamp


def save_json(path, value):
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )


def revenue_calculations(engine, driver, origin, at, result):
    """Reproduce the returned zone ranking without loading another model."""
    forecast = engine.city.forecast(at, 96)
    profile = engine.store.profile(driver)
    rates = engine.market_rates(forecast, profile, at, driver)
    calculations = []
    for row in result["alternatives"]:
        _, minutes = engine.distance(origin, row["zone"], profile)
        index = max(
            0,
            math.ceil(
                (at + pd.Timedelta(minutes=minutes) - forecast["slots"][0]) / SLOT
            ),
        )
        z = forecast["zones"].index(row["zone"])
        rate = float(rates[index : index + 4, z].mean())
        score = rate * (60 - minutes) / 60
        assert round(score, 2) == row["estimated_revenue_next_hour"]
        calculations.append(
            {
                **row,
                "income_basis": "gross_revenue",
                "working_minutes_after_move": round(60 - minutes, 3),
                "estimated_revenue_per_hour_unrounded": rate,
                "score_unrounded": score,
                "forecast_window_start": str(forecast["slots"][index]),
                "forecast_window_end_exclusive": str(
                    forecast["slots"][min(index + 3, len(forecast["slots"]) - 1)]
                    + SLOT
                ),
            }
        )
    return calculations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver-id", default="23357")
    parser.add_argument("--zone", default="1")
    parser.add_argument("--as-of", default="2025-12-21 01:00:00")
    parser.add_argument("--text", default="где выгодный район поблизости?")
    parser.add_argument("--db", default="data/server/city-v1.sqlite3")
    parser.add_argument("--models", default="artifacts/city-v1")
    parser.add_argument("--output", default="runs/client_23357_2025-12-21_0100_zone_1")
    parser.add_argument("--wav", action="store_true")
    args = parser.parse_args()
    driver = identifier(args.driver_id)
    zone = identifier(args.zone)
    at = timestamp(args.as_of)
    output = Path(args.output).resolve()
    if output.exists() and any(output.iterdir()):
        parser.error(
            "Укажите новую папку --output: существующие результаты не перезаписываются"
        )
    output.mkdir(parents=True, exist_ok=True)
    request = {"text": args.text, "action": "auto", "as_of": str(at)}
    state = {
        "event_id": "example-state-" + secrets.token_hex(8),
        "at": str(at),
        "zone": zone,
        "status": "available",
    }
    metadata = {
        "status": "running",
        "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "driver_id": driver,
        "scenario_time": str(at),
        "timezone": "Asia/Yakutsk",
        "source_database": str(Path(args.db).resolve()),
        "models": str(Path(args.models).resolve()),
        "transport": "FastAPI TestClient: real ASGI routes in process; no listening HTTP server",
        "source_database_modified": False,
        "position_is_assumed": True,
        "initial_zone": zone,
        "income_basis": "gross_revenue",
        "audio_verified": False,
    }
    save_json(output / "run.json", metadata)
    save_json(output / "request.json", request)
    save_json(output / "driver_state.json", state)
    with tempfile.TemporaryDirectory(
        prefix=".example-db-", dir=output.parent
    ) as folder:
        target = Path(folder) / "city.sqlite3"
        assert target.resolve().is_relative_to(output.parent)
        with closing(
            sqlite3.connect(Path(args.db).resolve().as_uri() + "?mode=ro", uri=True)
        ) as source:
            original = {
                name: source.execute(
                    "SELECT COUNT(*) FROM " + name + " WHERE driver_id=?", (driver,)
                ).fetchone()[0]
                for name in ("drivers", "driver_states", "shifts", "bids", "trips")
            }
            with closing(sqlite3.connect(target)) as destination:
                source.backup(destination)
        admin = secrets.token_urlsafe(32)
        app = create_backend(target, args.models, admin, worker_interval=0)
        engine = app.state.assistant
        store = app.state.store
        engine.now = lambda: at
        metadata["driver_records_in_source"] = original
        stages = []
        patches = []
        with TestClient(app) as client:

            def checked(method, path, **kwargs):
                response = client.request(method, path, **kwargs)
                if response.status_code != 200:
                    raise RuntimeError(
                        f"{path}: {response.status_code} {response.text}"
                    )
                return response

            registration = checked(
                "POST",
                "/admin/drivers",
                headers={"X-Admin-Key": admin},
                json={"driver_id": driver},
            ).json()
            auth = {"Authorization": "Bearer " + registration["access_token"]}
            checked("POST", "/me/state", headers=auth, json=state)
            profile = checked("GET", "/me/profile", headers=auth).json()
            save_json(output / "driver_profile.json", profile)

            def watch(obj, name, description, summarize):
                original_method = getattr(obj, name)

                @wraps(original_method)
                def traced(*values, **kwargs):
                    start = time.perf_counter()
                    result = original_method(*values, **kwargs)
                    stages.append(
                        {
                            "stage": description,
                            "function": f"{type(obj).__name__}.{name}",
                            "start_ms": round((start - started) * 1000, 3),
                            "duration_ms": round(
                                (time.perf_counter() - start) * 1000, 3
                            ),
                            "result": summarize(result),
                        }
                    )
                    return result

                patches.append((obj, name, original_method))
                setattr(obj, name, traced)

            watch(
                store,
                "authenticate",
                "Проверка личного токена",
                lambda r: {"driver_id": r},
            )
            watch(
                engine,
                "context",
                "Чтение состояния и профиля",
                lambda r: {
                    "zone": r[2],
                    "completed_rides_today": r[3]["rides"],
                    "income_basis": "gross_revenue",
                },
            )
            watch(
                engine.city,
                "forecast",
                "Прогноз спроса общей нейросетью",
                lambda r: {
                    "shape": list(r["counts"].shape),
                    "first_slot": str(r["slots"][0]),
                    "history_end_exclusive": r["history_end"],
                    "fresh_city_history": r["fresh_city_history"],
                    "warnings": r["warnings"],
                },
            )
            watch(
                engine,
                "market_rates",
                "Расчёт выручки по районам с учётом водителя",
                lambda r: {"shape": list(r.shape), "income_basis": "gross_revenue"},
            )
            watch(
                store,
                "log_recommendation",
                "Сохранение персональной рекомендации",
                lambda r: {"recommendation_id": r},
            )
            started = time.perf_counter()
            response = checked("POST", "/me/assistant", headers=auth, json=request)
            elapsed = (time.perf_counter() - started) * 1000
            for obj, name, original_method in patches:
                setattr(obj, name, original_method)
            result = response.json()
            assert result["driver_id"] == driver and result["action"] == "waiting_zone"
            save_json(output / "response.json", result)
            (output / "speech.txt").write_text(
                result["speech_text"] + "\n", encoding="utf-8"
            )
            trace = {
                "endpoint": "POST /me/assistant",
                "status_code": response.status_code,
                "total_duration_ms": round(elapsed, 3),
                "intent": {
                    "input": args.text,
                    "resolved_action": result["action"],
                    "method": "keyword routing; no LLM",
                    **result["search_limits"],
                },
                "stages": sorted(stages, key=lambda row: row["start_ms"]),
                "selection": {
                    "candidate_scope": "known numbered zones within travel limit",
                    "top_k": len(result["alternatives"]),
                    "recommended_zone": result["recommended_zone"],
                    "criterion": "revenue_per_working_hour * (60 - travel_minutes) / 60",
                    "income_basis": "gross_revenue",
                },
                "warning": "These are timings of one local example, not a throughput benchmark",
            }
            save_json(output / "processing_trace.json", trace)
            personal_profile = store.profile(driver)
            calculations = revenue_calculations(engine, driver, zone, at, result)
            save_json(
                output / "calculation.json",
                {
                    "income_basis": "gross_revenue",
                    "formula": trace["selection"]["criterion"],
                    "alternatives": calculations,
                },
            )
            city_result = checked(
                "GET",
                "/me/forecast",
                headers=auth,
                params={"as_of": str(at), "steps": 8},
            ).json()
            save_json(output / "city_forecast.json", city_result)
            if args.wav:
                audio = checked(
                    "POST", "/me/assistant/audio", headers=auth, json=request
                )
                assert audio.content[:4] == b"RIFF" and audio.content[8:12] == b"WAVE"
                (output / "answer.wav").write_bytes(audio.content)
                metadata["audio_verified"] = True
                metadata["audio_bytes"] = len(audio.content)
        metadata["status"] = "complete"
        metadata["response_duration_ms"] = round(elapsed, 3)
        save_json(output / "run.json", metadata)

    (output / "request.http").write_text(
        "@baseUrl = http://127.0.0.1:8000\n@driverToken = REPLACE_WITH_DRIVER_TOKEN\n\n"
        "### State supplied by the client\nPOST {{baseUrl}}/me/state\nAuthorization: Bearer {{driverToken}}\nContent-Type: application/json\n\n"
        + json.dumps(state, ensure_ascii=False, indent=2)
        + "\n\n### Text request\nPOST {{baseUrl}}/me/assistant\nAuthorization: Bearer {{driverToken}}\nContent-Type: application/json\n\n"
        + json.dumps(request, ensure_ascii=False, indent=2)
        + "\n\n### Voice response to the same query\nPOST {{baseUrl}}/me/assistant/audio\nAuthorization: Bearer {{driverToken}}\nContent-Type: application/json\n\n"
        + json.dumps(request, ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )
    best = result["alternatives"][0]
    table = "\n".join(
        f"  Район {r['zone']}: переезд {r['travel_minutes']} мин, {r['travel_km']} км; расчётная выручка за следующий час {r['estimated_revenue_next_hour']} руб."
        for r in result["alternatives"]
    )
    warnings = "\n".join("  - " + w for w in result["warnings"])
    explanation = f"""ПРИМЕР ЗАПРОСА КЛИЕНТА {driver}

Запрос: «{args.text}»
Сценарное время: {at}, Asia/Yakutsk. Эта дата выбрана из доступного архива.
Начальный район: {zone}, условное положение, выбранное для примера.
Записи водителя в исходной базе: {json.dumps(original,ensure_ascii=False)}.
При отсутствии личных поездок сервер использует общую статистику обслуживания.
Порог выручки водителя: {personal_profile.minimum_net_per_hour:g} руб./ч.
Основа всех денежных расчётов: выручка (income_basis=gross_revenue).

КУДА ИДЁТ ЗАПРОС
Клиент обращается к серверу: POST http://127.0.0.1:8000/me/assistant.
В заголовке Authorization передаётся личный Bearer-токен. По нему сервер определяет
driver_id={driver}; передавать чужой ID в теле запроса не требуется.
До запроса клиент сообщает своё состояние через POST /me/state.
Реальные токены в файлах этого примера не сохраняются.

КАК ОБРАБАТЫВАЕТСЯ
1. API проверяет токен и поля запроса.
2. Текст разбирается по ключевым фразам: вопрос про район -> waiting_zone;
   «поблизости» -> до {result['search_limits']['max_travel_minutes']} минут переезда.
   Лимит можно заменить полем max_travel_minutes; это допущение продукта.
3. Из базы читаются район, профиль, состояние и доступная история этого водителя.
4. Общая нейросеть спроса получает только закрытые интервалы до {at}.
   Возвращается прогноз 96 интервалов по 58 зонам. Модель принятия ставки в этом
   запросе не используется. Новое обучение при запросе не запускается.
5. Сервер оценивает выручку: спрос, историческая конкуренция, средняя цена и время
   поездки, личная история, если она есть. Отбирает близкие районы.
6. Ожидаемая выручка следующего часа учитывает оставшееся после переезда время.
   Четвертьчасовые прогнозы берутся начиная с границы после прибытия.
   Итоговый показатель — приближение, а не точная симуляция поездок.
7. Сохраняется рекомендация {result['recommendation_id']}, возвращается JSON.
8. Текст из speech_text отображается клиенту. POST /me/assistant/audio с тем же
   запросом повторно рассчитывает ответ и синтезирует локальный русский WAV.

ФАКТИЧЕСКИЙ РЕЗУЛЬТАТ ЭТОГО ЗАПУСКА
Рекомендуемый район: {result['recommended_zone']}.
{table}

Голосовой текст:
{result['speech_text']}

Текст для клиента с пояснением:
{"Можно остаться в текущем районе." if result['recommended_zone']==zone else f"Можно переехать в район {best['zone']}: примерно {best['travel_minutes']} минут."}
Расчётная выручка за следующий час: около {best['estimated_revenue_next_hour']} руб.
Число expected_city_orders_next_hour в JSON относится ко всем заказам района,
а не к количеству поездок, которое выполнит этот водитель.

ПРЕДУПРЕЖДЕНИЯ МОДЕЛИ
{warnings}
Расстояния оценены между центрами районов, внутри района подача условно нулевая.
Точные координаты, дорожные маршруты и пробки не учитываются.
Прогноз выручки — оценка по городским данным, а не гарантированный заработок.

КАК ВЫПОЛНЕН ПРИМЕР
Реальные обученные веса и копия реального архива. Состояние нового клиента
создано только во временной копии. Исходная база не изменялась.
Использован FastAPI TestClient: обработчики API действительно выполнены внутри
процесса; отдельный HTTP-сервер не запускался. Адрес выше — адрес обычного запуска.
Время одного локального JSON-запроса: {elapsed:.1f} мс. Это не нагрузочный тест.
WAV проверен: {metadata['audio_verified']}.

ФАЙЛЫ
request.json / request.http — точный запрос и HTTP-примеры без секретов.
driver_state.json / driver_profile.json — состояние и настройки клиента.
response.json — полный фактический ответ API.
processing_trace.json — вызванные функции и измеренные времена обработки.
calculation.json — проверяемая арифметика ранжирования выданных вариантов.
city_forecast.json — общий прогноз всех районов на следующие два часа.
speech.txt / answer.wav — текст озвучивания и звук, если указан --wav.
run.json — происхождение данных, допущения и результат запуска.
"""
    (output / "explanation.txt").write_text(explanation, encoding="utf-8")
    print(
        json.dumps(
            {
                "output": str(output),
                "recommended_zone": result["recommended_zone"],
                "estimated_revenue_next_hour": best["estimated_revenue_next_hour"],
                "income_basis": "gross_revenue",
                "audio_verified": metadata["audio_verified"],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
