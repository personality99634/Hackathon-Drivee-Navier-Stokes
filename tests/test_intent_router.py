"""Deterministic routing semantics; real-language validation lives in runs/voice_demo."""

import numpy as np
import pytest

from driver_demand.backend.intent_router import INTENTS, UNSUPPORTED, SemanticRouter


class Encoder:
    model_id = "test-encoder"
    revision = "fixed"
    dimension = 9

    def __init__(self):
        self.calls = []
        self.vectors = {}
        for i, (action, (_, examples)) in enumerate(INTENTS.items()):
            for text in (*examples, action):
                self.vectors[text] = np.eye(9)[i]
        for text in UNSUPPORTED:
            self.vectors[text] = np.eye(9)[7]
        self.vectors["unrelated"] = np.eye(9)[8]
        self.vectors["unsupported"] = np.eye(9)[7]
        self.vectors["ambiguous"] = (np.eye(9)[0] + np.eye(9)[4]) / np.sqrt(2)

    def encode(self, texts):
        self.calls.append(texts)
        return np.array([self.vectors[t] for t in texts], dtype=np.float32)


@pytest.mark.parametrize("action", INTENTS)
def test_cosine_routes_all_seven_functions(action):
    result = SemanticRouter(Encoder()).route(action)
    assert result["status"] == "matched" and result["action"] == action
    assert result["candidates"][0]["action"] == action
    assert result["score_meaning"] == "cosine_similarity_not_probability"


@pytest.mark.parametrize(
    "text,status",
    [
        ("unrelated", "out_of_scope"),
        ("unsupported", "out_of_scope"),
        ("ambiguous", "ambiguous"),
    ],
)
def test_no_forced_action_when_uncertain(text, status):
    result = SemanticRouter(Encoder()).route(text)
    assert result["status"] == status and result["action"] is None


def test_catalogue_embeddings_cached_between_drivers():
    encoder = Encoder()
    router = SemanticRouter(encoder)
    router.route("orders")
    router.route("break")
    assert len(encoder.calls) == 3
    assert len(encoder.calls[0]) == sum(len(v[1]) for v in INTENTS.values()) + len(
        UNSUPPORTED
    )


def test_blank_text_does_not_call_encoder():
    encoder = Encoder()
    result = SemanticRouter(encoder).route("  \n\t ")
    assert result["status"] == "out_of_scope" and result["action"] is None
    assert not encoder.calls


@pytest.mark.parametrize("text,action", [
    ("Выгодные районы", "waiting_zone"), ("Покажи выгодный район", "waiting_zone"),
    ("Когда выйти и закончить?", "shift_plan"), ("План смены", "shift_plan"),
    ("Выгодный заказ", "orders"), ("Ставка AI", "bid"),
    ("Выгодные районы после высадки", "after_dropoff"), ("Перерыв", "break"),
    ("Итоги смены", "daily_report"),
])
def test_explicit_feature_names_share_city_and_recorded_contract_without_fake_cosine(text, action):
    encoder = Encoder()
    result = SemanticRouter(encoder).route(text)
    assert result["status"] == "matched" and result["action"] == action
    assert result["method"] == "explicit_advice_name" and result["score"] is None
    assert not encoder.calls
