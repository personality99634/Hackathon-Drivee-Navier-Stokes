"""Russian paraphrase development check of the frozen router.

Examples are deliberately separate from the routing catalogue. This is a small
engineering check, not a benchmark or an estimate of real speech accuracy.
The initial results were used to revise catalogue descriptions, not model weights.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np
from driver_demand.backend.intent_router import INTENTS, UNSUPPORTED, SemanticRouter


EXAMPLES = {
    "waiting_zone": (
        "Я в первом районе. Где поблизости обычно больше клиентов?",
        "Стою без дела. Подскажи, куда переставить машину.",
        "Какое место выбрать для ожидания новых поездок?",
    ),
    "shift_plan": (
        "Утром или вечером лучше сегодня подрабатывать?",
        "Мне завтра выходить в шесть или ближе к девяти?",
        "Помоги выбрать оптимальные рабочие часы на сегодня.",
    ),
    "orders": (
        "Что из предложений в списке принесёт мне больше прибыли?",
        "В ленте десять поездок, какую выгоднее забрать?",
        "Отметь заказы с хорошим заработком за час.",
    ),
    "bid": (
        "Пассажир указал триста рублей. Сколько запросить с моей стороны?",
        "Можно поднять цену до пятисот и всё равно получить поездку?",
        "Рассчитай адекватное встречное предложение по стоимости.",
    ),
    "after_dropoff": (
        "Я довезу человека до центра, где потом искать следующую поездку?",
        "Заканчиваю доставку у вокзала. В какой район ехать дальше?",
        "После того как пассажир выйдет, стоит ли уезжать из этого места?",
    ),
    "break": (
        "Спина затекла, уже полсмены за рулём. Может остановиться?",
        "Хочу перекусить. Сейчас подходящий момент?",
        "Пять часов без остановки. Не пора ли взять паузу?",
    ),
    "daily_report": (
        "Подсчитай заработанное мной за сегодня.",
        "Сколько денег осталось после затрат за эту смену?",
        "Покажи, какую дополнительную прибыль могли дать твои советы.",
    ),
    None: (
        "Сделай экран поярче",
        "Есть ли пробки на Ленинградской?",
        "Запиши номер телефона пассажира",
        "Скажи курс доллара",
        "Включи кондиционер",
        "Удали мою учётную запись",
        "Проложи маршрут до аэропорта",
        "Что думаешь об этом?",
        "Что мне делать дальше?",
        "Хочу заработать",
        "Закажи такси домой",
        "Мне нужна помощь с возвратом денег за поездку",
    ),
}


def main():
    router = SemanticRouter()
    start = time.perf_counter()
    rows = []
    for expected, examples in EXAMPLES.items():
        for text in examples:
            begun = time.perf_counter()
            result = router.route(text)
            rows.append(
                {
                    "text": text,
                    "expected_action": expected,
                    "correct": result["action"] == expected,
                    "duration_ms": round((time.perf_counter() - begun) * 1000, 2),
                    **result,
                }
            )
    vectors = router.encoder.encode(
        ["Где ожидается больше пассажиров?", "Пора ли мне отдохнуть?"]
    )
    supported = [row for row in rows if row["expected_action"] is not None]
    unsupported = [row for row in rows if row["expected_action"] is None]
    accepted = [row for row in rows if row["action"] is not None]
    report = {
        "description": "Development smoke set used to revise catalogue descriptions; not an independent benchmark",
        "model": router.encoder.model_id,
        "revision": router.encoder.revision,
        "catalogue_sha256": hashlib.sha256(
            json.dumps(
                [INTENTS, UNSUPPORTED], ensure_ascii=False, sort_keys=True
            ).encode("utf-8")
        ).hexdigest(),
        "training_performed": False,
        "vectors_shape": list(vectors.shape),
        "vector_norms": np.linalg.norm(vectors, axis=1).tolist(),
        "elapsed_seconds": round(time.perf_counter() - start, 2),
        "supported_correct": sum(row["correct"] for row in supported),
        "supported_total": len(supported),
        "unsupported_rejected": sum(row["correct"] for row in unsupported),
        "unsupported_total": len(unsupported),
        "accepted_correct": sum(row["correct"] for row in accepted),
        "accepted_total": len(accepted),
        "examples": rows,
    }
    target = (
        Path(__file__).resolve().parents[1]
        / "runs"
        / "voice_demo"
        / "semantic_validation.json"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {key: value for key, value in report.items() if key != "examples"},
            ensure_ascii=False,
            indent=2,
        )
    )
    for row in rows:
        if not row["correct"]:
            print(json.dumps(row, ensure_ascii=False))
    print(f"Saved {target}")


if __name__ == "__main__":
    main()
