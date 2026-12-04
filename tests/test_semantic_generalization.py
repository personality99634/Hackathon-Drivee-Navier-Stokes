"""Optional integration checks against the installed, pinned MiniLM weights.

No download in tests. Pairs distinguish advice from an action and a future plan
from an earnings report; none is a literal catalogue example.
"""

import pytest

from driver_demand.backend.embedding import DEFAULT_MODEL_PATH
from driver_demand.backend.intent_router import INTENTS, SemanticRouter


@pytest.fixture(scope="module")
def real_router():
    if not (DEFAULT_MODEL_PATH / "model.onnx").is_file():
        pytest.skip("Pinned semantic model is not installed")
    router = SemanticRouter()
    router.warmup()
    return router


@pytest.mark.parametrize("text,action", [
    ("Порекомендуй локацию с активным спросом", "waiting_zone"),
    ("Сколько сегодня получилось по деньгам?", "daily_report"),
    ("Сколько за это запросить у пассажира?", "bid"),
    ("Куда потом переехать от точки высадки?", "after_dropoff"),
    ("Порекомендуй время начала рабочего дня", "shift_plan"),
    ("Весь день за рулем, когда передохнуть?", "break"),
    ("Какой из этих заказов разумнее выбрать?", "orders"),
    ("Стоит ли принять третий заказ?", "orders"),
    ("Сколько поездок я уже закрыл?", "daily_report"),
])
def test_real_encoder_distinguishes_advice_goals(real_router, text, action):
    assert text not in {e for _, examples in INTENTS.values() for e in examples}
    result = real_router.route(text)
    assert result["status"] == "matched"
    assert result["action"] == action


@pytest.mark.parametrize("text", [
    "Предложи второму заказу триста рублей",
    "Не бери этот заказ",
    "Включи радио в машине",
])
def test_advice_router_does_not_convert_actions_to_price_advice(real_router, text):
    assert real_router.route(text)["status"] != "matched"
