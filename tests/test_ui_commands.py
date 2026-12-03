"""Independent command examples and adversarial no-action cases.

No model download in unit tests. The real pinned MiniLM evaluation and timings
are reproducible with runs/ui-commands/evaluate.py.
"""

import numpy as np
import pytest

from driver_demand.backend.ui_commands import SEMANTIC_EXAMPLES, UiCommandRouter, _semantic_text


class NoEncoder:
    def encode(self, texts):
        raise AssertionError("Exact commands must not call the embedding model")


class SemanticEncoder:
    model_id = "test-semantic-encoder"

    def __init__(self, query_action="unsupported"):
        self.calls = []
        actions = list(SEMANTIC_EXAMPLES)
        self.anchors = {_semantic_text(text): np.eye(len(actions))[index] for index, (_, examples) in enumerate(SEMANTIC_EXAMPLES.items()) for text in examples}
        self.query = np.eye(len(actions))[actions.index(query_action)]

    def encode(self, texts):
        self.calls.append(list(texts))
        if len(texts) == 1:
            return np.array([self.query], dtype=np.float32)
        return np.array([self.anchors.get(text, self.query) for text in texts], dtype=np.float32)


@pytest.mark.parametrize("text,action,fields", [
    ("Эй, Драйви, прими первый заказ!", "accept_order", {"selector": {"kind": "ordinal", "index": 1, "profitable": False}}),
    ("Пожалуйста, возьми третью заявку", "accept_order", {"selector": {"kind": "ordinal", "index": 3, "profitable": False}}),
    ("возьми второй выгодный заказ", "accept_order", {"selector": {"kind": "ordinal", "index": 2, "profitable": True}}),
    ("бери первый из выгодных заказов", "accept_order", {"selector": {"kind": "ordinal", "index": 1, "profitable": True}}),
    ("принять заказ № 672631", "accept_order", {"selector": {"kind": "id", "order_id": "672631", "profitable": False}}),
    ("прими заказ номер 764012", "accept_order", {"selector": {"kind": "id", "order_id": "764012", "profitable": False}}),
    ("прими следующий заказ", "accept_order", {"selector": {"kind": "next", "profitable": False}}),
    ("бери", "accept_order", {"selector": {"kind": "current", "profitable": False}}),
    ("прими заказ", "accept_order", {"selector": {"kind": "current", "profitable": False}}),
    ("прими 3-й заказ", "accept_order", {"selector": {"kind": "ordinal", "index": 3, "profitable": False}}),
    ("предложи первому выгодными заказу 200 рублей", "bid_order", {"price": 200.0, "price_mode": "explicit", "selector": {"kind": "ordinal", "index": 1, "profitable": True}}),
    ("Эй драйви поставь на второй заказ триста пятьдесят", "bid_order", {"price": 350.0, "price_mode": "explicit"}),
    ("ставь двести рублей пятьдесят копеек", "bid_order", {"price": 200.5}),
    ("предложи 200 рублей за первый заказ", "bid_order", {"price": 200.0, "selector": {"kind": "ordinal", "index": 1, "profitable": False}}),
    ("прими этот заказ за 250", "bid_order", {"price": 250.0, "selector": {"kind": "current", "profitable": False}}),
    ("возьми за двести пятьдесят", "bid_order", {"price": 250.0}),
    ("предложи этому заказу ставку AI", "bid_order", {"price_mode": "ai", "selector": {"kind": "current", "profitable": False}}),
    ("предложи второму выгодному заказу цену помощника", "bid_order", {"price_mode": "ai", "selector": {"kind": "ordinal", "index": 2, "profitable": True}}),
    ("ставь аи на первый заказ", "bid_order", {"price_mode": "ai"}),
    ("заверши поездку", "complete_trip", {}),
    ("закончить текущий заказ", "complete_trip", {}),
    ("скип", "skip_trip", {}),
    ("промотай время поездки до смарт уведомления", "skip_trip", {}),
    ("открой второй заказ", "open_order", {"selector": {"kind": "ordinal", "index": 2, "profitable": False}}),
    ("покажи подробности третьего выгодного заказа", "open_order", {"selector": {"kind": "ordinal", "index": 3, "profitable": True}}),
    ("разверни карточку выбранного заказа", "open_order", {"selector": {"kind": "current", "profitable": False}}),
    ("закрой карточку заказа", "close", {}),
    ("вернись к списку заказов", "close", {}),
    ("открой заказы", "navigate", {"tab": "orders"}),
    ("переключись на вкладку доходы", "navigate", {"tab": "income"}),
    ("перейди в раздел оплата", "navigate", {"tab": "payment"}),
    ("покажи выбор района", "navigate", {"tab": "zone"}),
    ("открой вкладку приоритет", "navigate", {"tab": "priority"}),
    ("пролистай список вниз", "scroll", {"direction": "down"}),
    ("листай вверх", "scroll", {"direction": "up"}),
    ("включи уведомления о заказах", "notifications", {"enabled": True}),
    ("поставь статус занят", "notifications", {"enabled": False}),
    ("Я свободен", "notifications", {"enabled": True}),
    ("В каком мы районе?", "current_zone", {}),
    ("Где я сейчас нахожусь?", "current_zone", {}),
    ("Куда мы сейчас едем?", "trip_info", {}),
    ("Сколько времени осталось до завершения поездки?", "trip_info", {}),
    ("Что ты умеешь?", "help", {}),
    ("давай примем второй заказ", "accept_order", {"selector": {"kind": "ordinal", "index": 2, "profitable": False}}),
    ("возьми самый первый заказ в списке", "accept_order", {"selector": {"kind": "ordinal", "index": 1, "profitable": False}}),
    ("первому из выгодных предложи 200 рублей", "bid_order", {"price": 200.0, "selector": {"kind": "ordinal", "index": 1, "profitable": True}}),
    ("поставь 350 на 2-й заказ", "bid_order", {"price": 350.0, "selector": {"kind": "ordinal", "index": 2, "profitable": False}}),
    ('переключи на вкладку "С моими доходами"', "navigate", {"tab": "income"}),
    ("поездка закончена, заверши её", "complete_trip", {}),
    ("покажи мне следующий заказ", "open_order", {"selector": {"kind": "next", "profitable": False}}),
    ("выключи уведомления о новых заказах", "notifications", {"enabled": False}),
    ("первому из выгодных предложить 200 рублей", "bid_order", {"price": 200.0, "selector": {"kind": "ordinal", "index": 1, "profitable": True}}),
])
def test_exact_commands_without_model_latency(text, action, fields):
    result = UiCommandRouter(NoEncoder()).route(text)
    assert result["status"] == "matched", result
    assert result["action"] == action
    assert result["method"] == "strict_grammar"
    for key, value in fields.items():
        assert result[key] == value, result


@pytest.mark.parametrize("text", [
    "не прими первый заказ", "не надо брать заказ", "нет бери первый", "если выгодно прими первый заказ",
    "прими первый или второй заказ", "предложи первому 200 и возьми второй", "прими первый и второй заказ",
    "прими первый заказ потом заверши поездку", "завтра заверши поездку", "я сказал прими заказ",
    "скажи фразу прими первый заказ", "«прими первый заказ»", '"заверши поездку"',
    "предложи первому заказу -200", "предложи первому заказу минус двести", "предложи первому заказу +200",
    "предложи первому заказу 200 или 300", "предложи первому заказу 200 300", "предложи первому заказу 0",
    "предложи первому заказу 100001", "предложи первому заказу 200,123", "предложи первому заказу двести сто",
    "предложи первому заказу двести 50", "предложи первому заказу NaN", "предложи первому заказу infinity",
    "предложи первому заказу 200/2", "предложи первому заказу 1e3", "предложи первому заказу ставку",
    "предложи заказу", "прими выгодный заказ", "прими самый выгодный заказ", "прими последний заказ",
    "прими первый заказ до 300 рублей", "предложи первому заказу 200 рублей не больше", "прими 0-й заказ",
    "прими 101-й заказ", "предложи первому заказу 200, потом 300", "прими заказ номер 42 номер 43",
    "прими первый заказ и", "предложи этому заказу ставку ai 200", "прими два заказа",
    "первому из выгодных предложи -200 рублей", "давай примем первый и второй заказы",
    "давай не возьмем первый заказ", 'прими "первый заказ"',
    "не принимай первый заказеу",
])
def test_unsafe_or_underspecified_commands_never_execute(text):
    result = UiCommandRouter(NoEncoder()).route(text)
    assert result["status"] == "clarify", result
    assert "action" not in result


@pytest.mark.parametrize("text", [
    "Когда выгоднее выйти на линию?", "Не пора ли мне отдохнуть?", "Покажи выгодные заказы в районе",
    "Куда ехать после высадки пассажира?", "Составь план моей смены", "Сколько я заработал за смену?",
    "Какую цену предложить за этот заказ?", "Где выгодный район поблизости?",
])
def test_existing_assistant_functions_remain_read_only(text):
    result = UiCommandRouter(NoEncoder()).route(text)
    assert result["status"] == "assistant", result


@pytest.mark.parametrize("text,action", [
    ("соглашайся на вторую заявку", "accept_order"),
    ("забронируй третье предложение", "accept_order"),
    ("отметь текущую поездку завершенной", "complete_trip"),
    ("дай посмотреть первый выгодный заказ", "open_order"),
    ("уточни наше местоположение", "current_zone"),
])
def test_semantic_alias_requires_both_complete_grammar_and_embedding_agreement(text, action):
    result = UiCommandRouter(SemanticEncoder(action)).route(text)
    assert result["status"] == "matched", result
    assert result["action"] == action
    assert result["method"] == "semantic_guarded"
    denied = UiCommandRouter(SemanticEncoder("unsupported")).route(text)
    assert denied["status"] == "clarify"
    advice_instead = UiCommandRouter(SemanticEncoder("assistant")).route(text)
    assert advice_instead["status"] == "clarify"


@pytest.mark.parametrize("text", ["когда ты примешь заказ", "можно взять первый заказ", "как завершить поездку", "пассажир просит взять заказ", "я беру первый заказ", "заказ принят"])
def test_embedding_alone_cannot_authorize_a_mutation(text):
    result = UiCommandRouter(SemanticEncoder("accept_order")).route(text)
    assert result["status"] == "clarify"
    assert "action" not in result


def test_semantic_vectors_and_queries_cached():
    encoder = SemanticEncoder("current_zone")
    router = UiCommandRouter(encoder)
    assert not router.semantic_ready
    router.warmup()
    assert router.semantic_ready
    router.warmup()
    router.route("уточни наше местоположение")
    router.route("уточни наше местоположение")
    assert len(encoder.calls) == 2


def test_invalid_input_never_calls_model():
    router = UiCommandRouter(NoEncoder())
    for text in (None, "", "  ", "x" * 501, "эй драйви"):
        assert router.route(text)["status"] == "clarify"


@pytest.mark.parametrize("text", [
    "Где припарковаться и ждать пассажиров", "Мне остаться здесь или искать другой район",
    "Во сколько завтра начать смену", "Подбери время начала и конца работы",
    "Сравни поездки в списке и посоветуй подходящую", "Сколько поставить чтобы не продешевить",
    "После поездки остаться там или переехать", "Продолжать работу или взять паузу",
])
def test_read_only_advice_is_not_blocked_by_mutation_guards(text):
    result = UiCommandRouter(SemanticEncoder("assistant")).route(text)
    assert result["status"] == "assistant"
    assert "action" not in result
