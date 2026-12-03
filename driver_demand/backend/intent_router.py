"""Nearest semantic example routing over a frozen multilingual encoder.

The catalogue describes supported commands; it is not a training dataset.
No gradient, optimizer, classifier fitting or generated answer is involved.
"""

from __future__ import annotations

from functools import lru_cache
import threading

import numpy as np

from .embedding import SentenceEncoder
from .advice_commands import explicit_advice_action


INTENTS = {
    "waiting_zone": (
        "Район ожидания",
        (
            "Где выгодный район поблизости?",
            "Где лучше ждать заказы?",
            "В каком районе сейчас больше спрос?",
            "Куда переехать, чтобы заработать больше?",
            "Где мне встать в ожидании пассажиров?",
            "Подскажи перспективное место рядом со мной",
            "В какую часть города сейчас ехать за заказами?",
            "Мне оставаться здесь или сменить район?",
            "Я свободен, ищу место с большим количеством клиентов",
            "Где сейчас припарковаться и ждать новых поездок?",
            "Машина простаивает, посоветуй место ожидания",
            "Подскажи стоянку с хорошим спросом на такси",
        ),
    ),
    "shift_plan": (
        "План смены",
        (
            "Когда выгоднее выйти на линию?",
            "Составь план моей рабочей смены",
            "В какое время начать работать и во сколько закончить?",
            "Какие часы сегодня самые прибыльные?",
            "Во сколько завтра начать смену?",
            "Когда лучше работать сегодня?",
            "Подбери время начала и конца смены",
            "Когда сегодня заканчивать работу?",
            "В какой промежуток дня доход от работы максимальный?",
            "Планирую рабочую смену: выбрать утро, день или вечер?",
        ),
    ),
    "orders": (
        "Выгодные заказы",
        (
            "Покажи выгодные заказы в районе",
            "Какой заказ стоит взять?",
            "Найди самые прибыльные поездки из доступных",
            "Какие заказы есть рядом?",
            "Подскажи выгодную доставку",
            "Выбери лучший заказ из ленты",
            "Что сейчас выгоднее принять?",
            "На какие предложения пассажиров обратить внимание?",
            "Сравни поездки в списке и выбери самую выгодную",
            "Оцени все заявки и посоветуй одну из них",
            "Оцени доход в час по каждому заказу",
        ),
    ),
    "bid": (
        "Цена заказа",
        (
            "Какую цену предложить за этот заказ?",
            "Сколько поставить, чтобы выиграть заказ и не продешевить?",
            "Подбери ставку для поездки",
            "На какую сумму согласится пассажир?",
            "Можно ли предложить больше денег за этот заказ?",
            "За сколько рублей мне везти этого пассажира?",
            "Какую стоимость указать в предложении?",
            "Оцени цену поездки с учётом вероятности принятия ставки",
        ),
    ),
    "after_dropoff": (
        "После высадки",
        (
            "Куда ехать после высадки пассажира?",
            "Где ждать заказы, когда закончу эту поездку?",
            "Куда направиться после завершения доставки?",
            "В каком районе встать после текущего заказа?",
            "Когда высажу пассажира, куда двигаться дальше?",
            "Что делать после того как довезу клиента?",
            "После поездки лучше остаться там или переехать?",
            "Посоветуй район рядом с местом высадки",
        ),
    ),
    "break": (
        "Перерыв",
        (
            "Когда мне сделать перерыв?",
            "Я устал, пора отдохнуть?",
            "Стоит сейчас остановиться на отдых?",
            "Работаю четыре часа, можно передохнуть?",
            "Когда лучше пообедать?",
            "Продолжать сейчас работу или взять паузу?",
            "Не пора ли мне отдохнуть от заказов?",
            "Я давно за рулём, нужен отдых",
            "Чувствую усталость после долгой работы, стоит остановиться?",
        ),
    ),
    "daily_report": (
        "Итоги дня",
        (
            "Покажи итоги сегодняшнего дня",
            "Сколько я заработал за смену?",
            "Насколько больше я мог заработать с помощником?",
            "Подведи финансовые итоги работы",
            "Сколько поездок я выполнил сегодня?",
            "Покажи отчёт по доходам за день",
            "Сколько заказов я сделал и сколько заработал?",
            "Сравни мой доход с рекомендациями помощника",
            "Посчитай сегодняшний заработок",
            "Сколько денег принесли выполненные поездки?",
        ),
    ),
}

# Negative examples prevent a nearest neighbour being forced for every phrase.
UNSUPPORTED = (
    "Какая погода завтра?",
    "Расскажи анекдот",
    "Включи музыку",
    "Позвони моей жене",
    "Как приготовить суп?",
    "Сколько будет два плюс два?",
    "Открой настройки профиля",
    "Измени моё имя",
    "Спасибо, до свидания",
    "Привет, как твои дела?",
    "Помоги мне",
    "Не знаю, что спросить",
    "Закажи мне такси",
    "Отвези меня домой",
    "Отмени заказ",
    "Прими этот заказ",
    "Заверши поездку",
    "Переведи деньги пассажиру",
    "Сохрани контакт пассажира в телефонной книге",
    "Дай мне номер телефона клиента",
    "Построй автомобильный маршрут по навигатору",
    "Покажи дорогу до конкретного адреса",
    "Какой сейчас валютный курс?",
    "Обменяй доллары на рубли",
    "Мне нужны деньги",
    "Помоги увеличить заработок",
    "Расскажи, что ты умеешь",
    "Отправь жалобу на поведение пассажира",
    "Я хочу связаться с поддержкой и пожаловаться на клиента",
    "Поставь будильник утром",
    "Напомни мне о встрече завтра",
    "Покажи расписание самолётов",
    "Когда прилетает рейс из Москвы?",
    "Заблокируй пассажира",
    "Измени рейтинг клиента",
    "Удали историю моих поездок",
)


class SemanticRouter:
    def __init__(self, encoder=None, *, min_similarity=0.55, min_margin=0.045):
        # Dynamic int8 activation ranges depend on other texts in a batch.
        # Encode cached anchors individually, like live queries, so adding an
        # unrelated catalogue entry cannot change existing anchor vectors.
        self.encoder = encoder if encoder is not None else SentenceEncoder(batch_size=1)
        self.min_similarity = min_similarity
        self.min_margin = min_margin
        self._lock = threading.Lock()
        self._vectors = None
        self._examples = [
            (action, text)
            for action, (_, examples) in INTENTS.items()
            for text in examples
        ]

    def route(self, text: str) -> dict:
        if not text.strip():
            return {
                "status": "out_of_scope",
                "action": None,
                "candidates": [],
                "reason": "empty_text",
            }
        named = explicit_advice_action(text)
        if named is not None:
            return {"status": "matched", "action": named,
                    "method": "explicit_advice_name", "matched_example": text.strip(),
                    "candidates": [], "score": None, "margin": None,
                    "score_meaning": "exact_phrase_match_not_probability"}
        with self._lock:
            if self._vectors is None:
                self._vectors = self.encoder.encode(
                    [s for _, s in self._examples] + list(UNSUPPORTED)
                )
            vector = self.encoder.encode([text.strip()])[0]
            similarities = self._vectors @ vector
        scores = {}
        for index, (action, example) in enumerate(self._examples):
            value = float(similarities[index])
            if action not in scores or value > scores[action][0]:
                scores[action] = (value, example)
        ranked = sorted(scores, key=lambda action: scores[action][0], reverse=True)
        best = ranked[0]
        score, example = scores[best]
        margin = score - scores[ranked[1]][0]
        unsupported = float(np.max(similarities[len(self._examples) :]))
        if score < self.min_similarity or unsupported >= score - self.min_margin:
            status = "out_of_scope"
        elif margin < self.min_margin:
            status = "ambiguous"
        else:
            status = "matched"
        return {
            "status": status,
            "action": best if status == "matched" else None,
            "method": "nearest_cosine_example",
            "model": self.encoder.model_id,
            "model_revision": self.encoder.revision,
            "dimension": self.encoder.dimension,
            "score": round(score, 5),
            "margin": round(margin, 5),
            "unsupported_score": round(unsupported, 5),
            "matched_example": example,
            "thresholds": {
                "similarity": self.min_similarity,
                "margin": self.min_margin,
            },
            "score_meaning": "cosine_similarity_not_probability",
            "candidates": [
                {"action": a, "label": INTENTS[a][0], "score": round(scores[a][0], 5)}
                for a in ranked[:3]
            ],
        }


@lru_cache(maxsize=1)
def default_router():
    # All drivers in one server process share weights and catalogue vectors.
    return SemanticRouter()
