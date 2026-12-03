import json
from concurrent.futures import ThreadPoolExecutor
import sys
import threading
from types import ModuleType

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
import pytest

from driver_demand.backend.voice import (
    VoiceSessions,
    VoskRecognizerFactory,
    register_voice_routes,
    wake_span,
)


PCM = b"\x00\x00" * 8000


class FakeRecognizer:
    def __init__(self, results):
        self.results = iter(results)
        self.current = (False, "")
        self.calls = 0
        self.resets = 0

    def AcceptWaveform(self, data):
        self.calls += 1
        self.current = next(self.results, (False, ""))
        return self.current[0]

    def PartialResult(self):
        return json.dumps({"partial": self.current[1]})

    def Result(self):
        return json.dumps({"text": self.current[1]})

    def Reset(self):
        self.resets += 1


def session(results, **kwargs):
    recognizer = FakeRecognizer(results)
    manager = VoiceSessions(lambda: recognizer, **kwargs)
    session_id = manager.create("23357")["session_id"]
    return manager, session_id, recognizer


def test_command_requires_wake_and_same_sentence_is_supported():
    manager, sid, _ = session(
        [(True, "где выгодный район"), (True, "Эй, драйви, где выгодный район?")]
    )
    assert manager.feed(sid, "23357", 0, PCM)["command"] is None
    result = manager.feed(sid, "23357", 1, PCM)
    assert result["command"] == "где выгодный район"
    assert result["wake_detected"] is True
    assert result["utterance_id"]
    assert result["state"] == "waiting_wake"


@pytest.mark.parametrize("address", ["Эйдрайви", "эйдрайви", "ЭЙДРАЙВИ"])
def test_fused_complete_wake_preserves_original_command_offsets(address):
    assert wake_span(f"«{address}», где выгодный район?") == (1, 1 + len(address))
    phrase = f"{address}, где выгодный район?"
    manager, sid, _ = session([(True, phrase)])
    result = manager.feed(sid, "23357", 0, PCM)
    assert result["wake_detected"] and result["command"] == "где выгодный район"


@pytest.mark.parametrize("phrase", [
    "драйви где ждать", "яэйдрайви где ждать", "эйдрайвист где ждать",
    "эйдрайвик где ждать", "переэйдрайви где ждать", "эйдрайв где ждать",
])
def test_fused_wake_does_not_match_brand_alone_or_inside_another_word(phrase):
    assert wake_span(phrase) is None
    manager, sid, _ = session([(True, phrase)])
    assert manager.feed(sid, "23357", 0, PCM)["command"] is None


def test_revised_fused_partial_cannot_authorize_final_without_wake():
    manager, sid, _ = session([(False, "эйдрайви"), (True, "водитель"), (True, "где ждать")])
    assert manager.feed(sid, "23357", 0, PCM)["state"] == "listening"
    assert manager.feed(sid, "23357", 1, PCM)["command"] is None
    assert manager.feed(sid, "23357", 2, PCM)["command"] is None


def test_fused_smart_address_preserves_decimal_amount_and_earlier_negation():
    manager, created, *_ = reply_session([(True, "не бери, эйдрайви, ставь 200,50"),
                                          (True, "Эйдрайви, ставь 200,50")])
    sid = created["session_id"]
    first = manager.feed(sid, "23357", 0, PCM)
    assert first["command"] is None and first["smart_reply"]["action"] == "clarify"
    result = manager.feed(sid, "23357", 1, PCM)
    assert result["command"] == "ставь 200,50"
    assert result["smart_reply"] == {"action": "bid", "price": 200.5}


def test_partial_wake_then_separate_sentence_returns_only_final_command():
    manager, sid, _ = session(
        [
            (False, "эй драйве"),
            (True, "эй драйве"),
            (False, "когда мне"),
            (True, "когда мне делать перерыв"),
            (True, "какой район лучше"),
        ]
    )
    result = manager.feed(sid, "23357", 0, PCM)
    assert result["state"] == "listening" and result["wake_detected"]
    for seq in (1, 2):
        result = manager.feed(sid, "23357", seq, PCM)
        assert result["command"] is None and result["state"] == "listening"
    assert manager.feed(sid, "23357", 3, PCM)["command"] == "когда мне делать перерыв"
    assert manager.feed(sid, "23357", 4, PCM)["command"] is None


@pytest.mark.parametrize(
    "phrase",
    [
        "драйви где ждать",
        "эй водитель где ждать",
        "драйвер где ждать",
        "и драйве где ждать",
        "ней драйв где ждать",
        "эй драйверский район",
    ],
)
def test_nearby_non_wake_phrases_do_not_trigger(phrase):
    manager, sid, _ = session([(True, phrase)])
    result = manager.feed(sid, "23357", 0, PCM)
    assert result["state"] == "waiting_wake" and result["command"] is None


def test_empty_final_is_distinct_from_heartbeat_and_never_uses_old_smart_partial():
    manager, created, *_ = reply_session([
        (False, "бери"), (False, ""), (True, ""), (False, ""), (True, "пропусти"),
    ])
    sid = created["session_id"]
    partial = manager.feed(sid, "23357", 0, PCM)
    assert partial["heard"] == "бери" and partial["command"] is None
    assert "reason" not in manager.feed(sid, "23357", 1, PCM)
    rejected = manager.feed(sid, "23357", 2, PCM)
    assert rejected["reason"] == "no_speech"
    assert rejected["command"] is None and "speech_final_id" not in rejected
    assert rejected["state"] == "listening_reply"
    assert "reason" not in manager.feed(sid, "23357", 3, PCM)
    accepted = manager.feed(sid, "23357", 4, PCM)
    assert accepted["smart_reply"] == {"action": "skip"}
    assert accepted["command"] == "пропусти"


def test_revised_partial_wake_is_not_executed_as_command():
    manager, sid, _ = session(
        [(False, "эй драйви"), (True, "эй водитель"), (True, "где ждать заказы")]
    )
    manager.feed(sid, "23357", 0, PCM)
    revised = manager.feed(sid, "23357", 1, PCM)
    assert revised["command"] is None and revised["state"] == "waiting_wake"
    assert manager.feed(sid, "23357", 2, PCM)["command"] is None


def test_retries_are_idempotent_and_sequence_is_strict():
    manager, sid, recognizer = session([(True, "эй драйви где ждать")])
    first = manager.feed(sid, "23357", 0, PCM)
    assert manager.feed(sid, "23357", 0, PCM) == first
    assert recognizer.calls == 1
    for seq, data in ((0, b"\x01\x00"), (2, PCM)):
        with pytest.raises(HTTPException) as error:
            manager.feed(sid, "23357", seq, data)
        assert error.value.status_code == 409


def test_concurrent_duplicate_chunks_are_consumed_once():
    manager, sid, recognizer = session([(True, "эй драйви где ждать")])
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: manager.feed(sid, "23357", 0, PCM), range(4)))
    assert all(result == results[0] for result in results)
    assert recognizer.calls == 1


def test_wake_expires_in_wall_time():
    clock = [10.0]
    manager, sid, recognizer = session(
        [(True, "эй драйви"), (True, "где ждать")], clock=lambda: clock[0]
    )
    manager.feed(sid, "23357", 0, PCM)
    clock[0] += 16
    result = manager.feed(sid, "23357", 1, PCM)
    assert result["state"] == "waiting_wake"
    assert result["reason"] == "timeout" and result["command"] is None
    assert recognizer.resets == 1


def test_wake_expires_even_when_audio_uploaded_faster_than_real_time():
    manager, sid, _ = session(
        [(True, "эй драйви")] + [(False, "")] * 24 + [(True, "где ждать")]
    )
    for seq in range(25):
        manager.feed(sid, "23357", seq, PCM)
    result = manager.feed(sid, "23357", 25, PCM)
    assert result["command"] is None and result["reason"] == "timeout"


def test_session_ownership_and_idle_cleanup():
    clock = [0.0]
    manager, sid, _ = session([], clock=lambda: clock[0], per_driver=1)
    for operation in (
        lambda: manager.feed(sid, "other", 0, PCM),
        lambda: manager.close(sid, "other"),
    ):
        with pytest.raises(HTTPException) as error:
            operation()
        assert error.value.status_code == 404
    with pytest.raises(HTTPException) as error:
        manager.create("23357")
    assert error.value.status_code == 429
    clock[0] = 91
    manager.create("23357")
    assert sid not in manager.sessions


def test_closed_session_cannot_receive_audio():
    manager, sid, _ = session([])
    assert manager.close(sid, "23357") == {"status": "closed"}
    with pytest.raises(HTTPException) as error:
        manager.feed(sid, "23357", 0, PCM)
    assert error.value.status_code == 404


def test_model_is_lazy_and_missing_weights_have_actionable_error(tmp_path):
    manager = VoiceSessions(VoskRecognizerFactory(tmp_path))
    with pytest.raises(HTTPException) as error:
        manager.create("23357")
    assert error.value.status_code == 503
    assert "setup_voice.py" in error.value.detail
    assert manager.sessions == {}


def test_global_capacity_is_bounded():
    manager = VoiceSessions(lambda: FakeRecognizer([]), max_sessions=1)
    manager.create("first")
    with pytest.raises(HTTPException) as error:
        manager.create("second")
    assert error.value.status_code == 503


def test_failed_decoder_closes_uncertain_session_and_frees_capacity():
    class BrokenRecognizer(FakeRecognizer):
        def AcceptWaveform(self, data):
            raise ValueError("invalid decoder state")

    manager = VoiceSessions(lambda: BrokenRecognizer([]), per_driver=1)
    sid = manager.create("23357")["session_id"]
    with pytest.raises(HTTPException) as error:
        manager.feed(sid, "23357", 0, PCM)
    assert error.value.status_code == 503
    replacement = manager.create("23357")["session_id"]
    assert replacement != sid and sid not in manager.sessions


def test_authenticated_http_protocol_and_body_bounds():
    manager = VoiceSessions(
        lambda: FakeRecognizer([(True, "эй драйви сколько я заработал")])
    )
    app = FastAPI()

    def current_driver(authorization: str = Header(default="")):
        if authorization != "Bearer test":
            raise HTTPException(401)
        return "23357"

    register_voice_routes(app, current_driver, manager=manager)
    client = TestClient(app)
    assert client.post("/me/voice/sessions", json={}).status_code == 401
    client.headers["Authorization"] = "Bearer test"
    opened = client.post("/me/voice/sessions", json={})
    assert opened.status_code == 200 and opened.json()["next_sequence"] == 0
    url = f'/me/voice/sessions/{opened.json()["session_id"]}/audio?sequence=0'
    assert client.post(url, content=PCM).status_code == 415
    headers = {"Content-Type": "application/octet-stream"}
    assert client.post(url, content=b"1", headers=headers).status_code == 422
    assert client.post(url, content=b"0" * 64002, headers=headers).status_code == 413
    result = client.post(url, content=PCM, headers=headers)
    assert result.status_code == 200
    assert result.json()["command"] == "сколько я заработал"
    assert client.delete(url.split("/audio")[0]).json() == {"status": "closed"}


def reply_session(results, *, clock=None, remaining=20):
    recognizer = FakeRecognizer(results)
    now = [10.0] if clock is None else clock
    valid = [True]
    checks = []

    def validate(driver, offer_id):
        checks.append((driver, offer_id))
        if driver != "23357" or offer_id != "offer-a" or not valid[0]:
            raise HTTPException(409, "Offer unavailable")
        return {"remaining_seconds": remaining}

    manager = VoiceSessions(
        lambda: recognizer, clock=lambda: now[0], smart_offer_validator=validate
    )
    created = manager.create("23357", "offer-a")
    return manager, created, valid, now, checks, recognizer


def test_smart_reply_requires_active_owned_offer_even_before_model_load():
    manager = VoiceSessions(lambda: pytest.fail("Must not load model"))
    with pytest.raises(HTTPException) as error:
        manager.create("23357", "offer-a")
    assert error.value.status_code == 409
    assert not manager.sessions


@pytest.mark.parametrize(
    "text,reply",
    [
        ("бери", {"action": "accept"}),
        ("пропускай", {"action": "skip"}),
        ("ставь двести", {"action": "bid", "price": 200.0}),
        ("бери за 200,50", {"action": "bid", "price": 200.5}),
        ("эй драйви бери", {"action": "accept"}),
    ],
)
def test_smart_reply_is_final_only_and_needs_no_wake(text, reply):
    manager, created, _, _, checks, recognizer = reply_session(
        [(False, text), (True, text)]
    )
    sid = created["session_id"]
    assert created["state"] == "listening_reply"
    assert created["response_mode"] == "smart_reply"
    assert created["smart_offer_id"] == "offer-a"
    assert created["remaining_seconds"] == 20
    assert manager.feed(sid, "23357", 0, PCM)["command"] is None
    result = manager.feed(sid, "23357", 1, PCM)
    assert result["command"]
    assert result["smart_reply"] == reply
    assert result["state"] == "reply_complete"
    assert result["utterance_id"]
    assert all(item == ("23357", "offer-a") for item in checks)
    # A retry cannot duplicate recognition, while a second reply is blocked.
    assert manager.feed(sid, "23357", 1, PCM) == result
    assert recognizer.calls == 2
    with pytest.raises(HTTPException) as error:
        manager.feed(sid, "23357", 2, PCM)
    assert error.value.status_code == 409


def test_smart_reply_unknown_and_negative_keep_listening_without_command():
    manager, created, *_ = reply_session(
        [
            (True, "не бери эй драйви бери"),
            (True, "где выгодный район"),
            (True, "ставь -200"),
            (True, "ставь двести"),
        ]
    )
    sid = created["session_id"]
    for sequence in range(3):
        result = manager.feed(sid, "23357", sequence, PCM)
        assert result["command"] is None
        assert result["reason"] == "clarify"
        assert result["state"] == "listening_reply"
    assert manager.feed(sid, "23357", 3, PCM)["smart_reply"] == {
        "action": "bid",
        "price": 200.0,
    }


@pytest.mark.parametrize(
    "echo",
    [
        "Район 2, 500 рублей, до подачи не менее 2 минут.",
        "От района 48 до 46-го, 250 рублей, 1 километр",
        "от района сорок восемь до сорок шестого двести пятьдесят рублей один километр",
        "район двадцать шесть пятьсот рублей до подачи примерно три минуты",
        "пятьсот рублей",
        "до подачи не менее двух минут",
        "район два пятьсот рублей ставь двести",
    ],
)
def test_smart_reply_narration_echo_cannot_submit_or_consume_the_reply(echo):
    # Audio cancellation isolates the driver's voice on the phone. If echo
    # still reaches ASR, neither narration nor a mixed/ambiguous sentence may
    # execute an order. The same channel must accept the next clean reply.
    manager, created, *_ = reply_session([(True, echo), (True, "ставь двести")])
    sid = created["session_id"]
    result = manager.feed(sid, "23357", 0, PCM)
    assert result["command"] is None
    assert result["state"] == "listening_reply"
    assert result["smart_reply"]["action"] == "clarify"
    assert manager.feed(sid, "23357", 1, PCM)["smart_reply"] == {
        "action": "bid",
        "price": 200.0,
    }


def test_smart_offer_invalidation_blocks_already_open_voice_session():
    manager, created, valid, _, _, recognizer = reply_session([(True, "бери")])
    valid[0] = False
    with pytest.raises(HTTPException) as error:
        manager.feed(created["session_id"], "23357", 0, PCM)
    assert error.value.status_code == 409
    # Recognition is allowed; an unavailable offer never emits a command.
    assert recognizer.calls == 1


def test_smart_reply_server_deadline_does_not_reset_with_new_audio():
    manager, created, _, now, _, recognizer = reply_session(
        [(False, ""), (True, "бери")], remaining=3
    )
    manager.feed(created["session_id"], "23357", 0, PCM)
    now[0] += 3
    with pytest.raises(HTTPException) as error:
        manager.feed(created["session_id"], "23357", 1, PCM)
    assert error.value.status_code == 409
    assert recognizer.calls == 1


def test_smart_reply_never_transfers_to_other_driver():
    manager, created, *_ = reply_session([(True, "бери")])
    with pytest.raises(HTTPException) as error:
        manager.feed(created["session_id"], "23358", 0, PCM)
    assert error.value.status_code == 404
    with pytest.raises(HTTPException) as error:
        manager.create("23358", "offer-a")
    assert error.value.status_code == 409


def test_http_smart_reply_context_is_explicit_and_extra_bypass_fields_rejected():
    manager, _, *_ = reply_session([(True, "бери")])
    app = FastAPI()
    register_voice_routes(app, lambda: "23357", manager=manager)
    client = TestClient(app)
    assert (
        client.post(
            "/me/voice/sessions", json={"response_mode": "smart_reply"}
        ).status_code
        == 422
    )
    assert (
        client.post("/me/voice/sessions", json={"smart_offer_id": ""}).status_code
        == 422
    )
    assert (
        client.post("/me/voice/sessions", json={"smart_offer_id": "wrong"}).status_code
        == 409
    )
    response = client.post("/me/voice/sessions", json={"smart_offer_id": "offer-a"})
    assert response.status_code == 200
    assert response.json()["state"] == "listening_reply"


def test_vosk_reply_grammar_is_offer_only_and_preserves_negative_unknown_speech():
    class RecognizerWithGrammar(FakeRecognizer):
        grammar = None

        def SetGrammar(self, grammar):
            self.grammar = json.loads(grammar)

    class ModelVocabulary:
        def vosk_model_find_word(self, word):
            return -1 if word == "выстави" else 0

    class RecordingFactory(VoskRecognizerFactory):
        def __init__(self):
            self.model = ModelVocabulary()
            self.created = []

        def __call__(self):
            recognizer = RecognizerWithGrammar([(True, "бери")])
            self.created.append(recognizer)
            return recognizer

    factory = RecordingFactory()
    manager = VoiceSessions(
        factory, smart_offer_validator=lambda driver, offer: {"remaining_seconds": 20}
    )
    ordinary = manager.create("23357")
    assert factory.created[0].grammar is None
    assert manager.feed(ordinary["session_id"], "23357", 0, PCM)["command"] is None
    smart = manager.create("23357", "offer-a")
    vocabulary = factory.created[1].grammar
    assert {
        "[unk]",
        "не",
        "нет",
        "надо",
        "я",
        "передумал",
        "бери",
        "двести",
        "тысяч",
        "район",
        "от",
        "района",
        "километр",
        "километра",
        "километров",
        "до",
        "подачи",
        "примерно",
        "менее",
        "минут",
    }.issubset(vocabulary)
    assert "выстави" not in vocabulary
    assert manager.feed(smart["session_id"], "23357", 0, PCM)["smart_reply"] == {
        "action": "accept"
    }


class ManagedRecognizer(FakeRecognizer):
    def __init__(self, results):
        super().__init__(results)
        self.closes = 0

    def close(self):
        self.closes += 1


@pytest.mark.parametrize("phrase", [
    "ЭЙ, ДРАЙВИ, Предложи 200,50 рублей!",
    "Эй, драйв и: Предложи 200,50 рублей!",
])
def test_final_command_keeps_money_punctuation_and_free_speech(phrase):
    manager, sid, _ = session([(False, phrase), (True, phrase)])
    assert manager.feed(sid, "23357", 0, PCM)["command"] is None
    result = manager.feed(sid, "23357", 1, PCM)
    assert result["command"] == "Предложи 200,50 рублей"
    assert result["utterance_id"] and result["state"] == "waiting_wake"


def test_confirmed_separate_wake_preserves_next_free_command_without_smart_grammar():
    manager, sid, _ = session([
        (False, "Эй, драйви"), (True, "Эй, драйви!"),
        (False, "Открой третий заказ"),
        (True, "Открой третий заказ, покажи цену 200,50 рублей."),
    ])
    for sequence in range(3):
        assert manager.feed(sid, "23357", sequence, PCM)["command"] is None
    assert manager.feed(sid, "23357", 3, PCM)["command"] == "Открой третий заказ, покажи цену 200,50 рублей."


def test_punctuated_smart_wake_preserves_decimal_reply():
    manager, created, *_ = reply_session([(True, "ЭЙ, ДРАЙВИ: Бери за 200,50 рублей.")])
    result = manager.feed(created["session_id"], "23357", 0, PCM)
    assert result["command"] == "Бери за 200,50 рублей"
    assert result["smart_reply"] == {"action": "bid", "price": 200.5}


def test_decoder_resources_close_once_on_explicit_close_idle_cleanup_and_failure():
    clock = [0.0]
    made = []
    def factory():
        decoder = ManagedRecognizer([])
        made.append(decoder)
        return decoder
    manager = VoiceSessions(factory, clock=lambda: clock[0])
    first = manager.create("23357")["session_id"]
    manager.close(first, "23357")
    assert made[0].closes == 1
    second = manager.create("23357")["session_id"]
    clock[0] = 91
    third = manager.create("23357")["session_id"]
    assert second not in manager.sessions and made[1].closes == 1
    def fail(audio):
        raise RuntimeError("decoder failed")
    made[2].AcceptWaveform = fail
    with pytest.raises(HTTPException) as error:
        manager.feed(third, "23357", 0, PCM)
    assert error.value.status_code == 503 and made[2].closes == 1
    manager.create("23357")
    assert made[2].closes == 1


@pytest.mark.parametrize("failure", ["deadline", "offer"])
def test_smart_final_is_revalidated_after_decode_and_releases_resources(failure):
    now, valid = [10.0], [True]
    decoder = ManagedRecognizer([(True, "бери")])
    accept = decoder.AcceptWaveform
    def delayed(audio):
        if failure == "deadline":
            now[0] += 4
        else:
            valid[0] = False
        return accept(audio)
    decoder.AcceptWaveform = delayed
    def validate(driver, offer):
        if not valid[0]:
            raise HTTPException(409, "Offer unavailable")
        return {"remaining_seconds": 3}
    manager = VoiceSessions(lambda: decoder, clock=lambda: now[0], smart_offer_validator=validate)
    sid = manager.create("23357", "offer-a")["session_id"]
    with pytest.raises(HTTPException) as error:
        manager.feed(sid, "23357", 0, PCM)
    assert error.value.status_code == 409
    assert decoder.closes == 1 and not manager.sessions[sid].replies


def test_slow_final_offer_validation_rechecks_deadline_before_emitting_command():
    now, checks = [10.0], [0]
    decoder = ManagedRecognizer([(True, "бери")])
    def validate(driver, offer):
        checks[0] += 1
        if checks[0] == 3:
            now[0] += 4
        return {"remaining_seconds": 3}
    manager = VoiceSessions(lambda: decoder, clock=lambda: now[0], smart_offer_validator=validate)
    sid = manager.create("23357", "offer-a")["session_id"]
    with pytest.raises(HTTPException) as error:
        manager.feed(sid, "23357", 0, PCM)
    assert error.value.status_code == 409 and decoder.calls == 1 and decoder.closes == 1


def test_slow_final_cannot_reopen_expired_wake_gate():
    now = [10.0]
    decoder = ManagedRecognizer([(True, "эй драйви"), (True, "где ждать")])
    accept = decoder.AcceptWaveform
    def delayed(audio):
        if decoder.calls == 1:
            now[0] += 16
        return accept(audio)
    decoder.AcceptWaveform = delayed
    manager = VoiceSessions(lambda: decoder, clock=lambda: now[0])
    sid = manager.create("23357")["session_id"]
    manager.feed(sid, "23357", 0, PCM)
    result = manager.feed(sid, "23357", 1, PCM)
    assert result["command"] is None and result["state"] == "waiting_wake"
    assert result["reason"] == "timeout" and decoder.resets == 1 and decoder.closes == 0


def test_model_loading_cannot_extend_original_smart_deadline():
    now = [10.0]
    decoder = ManagedRecognizer([])
    def factory():
        now[0] += 4
        return decoder
    manager = VoiceSessions(factory, clock=lambda: now[0],
                            smart_offer_validator=lambda driver, offer: {"remaining_seconds": 3})
    with pytest.raises(HTTPException) as error:
        manager.create("23357", "offer-a")
    assert error.value.status_code == 409 and decoder.closes == 1 and not manager.sessions


def test_smart_voice_allows_reply_after_twenty_seconds_but_never_after_thirty():
    manager, created, _, now, _, _ = reply_session([(True, "бери")], remaining=50)
    assert created["remaining_seconds"] == 30
    now[0] += 25
    assert manager.feed(created["session_id"], "23357", 0, PCM)["command"] == "бери"
    manager, created, _, now, _, decoder = reply_session([(True, "бери")], remaining=50)
    now[0] += 30
    with pytest.raises(HTTPException) as error:
        manager.feed(created["session_id"], "23357", 0, PCM)
    assert error.value.status_code == 409 and decoder.calls == 0


def test_partial_packets_do_not_access_city_and_final_is_rechecked():
    manager, created, _, _, checks, _ = reply_session([(False, "бери"), (True, "бери")])
    sid = created["session_id"]
    before = len(checks)
    first = manager.feed(sid, "23357", 0, PCM)
    assert len(checks) == before and first["command"] is None
    final = manager.feed(sid, "23357", 1, PCM)
    assert len(checks) == before + 1 and final["command"] == "бери"
    assert set(final["timing"]) == {"processing_ms", "validation_ms", "decode_ms"}
    assert all(value >= 0 for value in final["timing"].values())
    assert final["timing"]["processing_ms"] >= final["timing"]["decode_ms"]
    assert manager.feed(sid, "23357", 1, PCM) == final


def test_cached_smart_final_is_not_replayed_after_offer_invalidation():
    manager, created, valid, _, _, recognizer = reply_session([(True, "бери")])
    sid = created["session_id"]
    assert manager.feed(sid, "23357", 0, PCM)["command"] == "бери"
    valid[0] = False
    with pytest.raises(HTTPException) as error:
        manager.feed(sid, "23357", 0, PCM)
    assert error.value.status_code == 409 and recognizer.calls == 1


@pytest.mark.parametrize("stage", ["accept_waveform", "read_result", "parse_result"])
def test_decoder_failure_log_has_stage_and_type_without_private_content(stage, caplog):
    decoder = ManagedRecognizer([(True, "private-transcript-token")])
    def broken(*_):
        raise RuntimeError("private-transcript-token PCM private-access-token")
    if stage == "accept_waveform":
        decoder.AcceptWaveform = broken
    elif stage == "read_result":
        decoder.Result = broken
    else:
        decoder.Result = lambda: "private-transcript-token invalid json"
    manager = VoiceSessions(lambda: decoder)
    sid = manager.create("23357")["session_id"]
    with pytest.raises(HTTPException) as error:
        manager.feed(sid, "23357", 0, PCM)
    assert error.value.status_code == 503 and decoder.closes == 1
    assert f"stage={stage}" in caplog.text
    assert ("exception_type=JSONDecodeError" if stage == "parse_result" else "exception_type=RuntimeError") in caplog.text
    assert "validation_ms=" in caplog.text and "decode_ms=" in caplog.text
    assert "private-transcript-token" not in caplog.text and "private-access-token" not in caplog.text


def test_recognizer_loading_does_not_hold_session_registry_lock():
    loading, release = threading.Event(), threading.Event()
    made = []
    def factory():
        decoder = ManagedRecognizer([(False, "")])
        made.append(decoder)
        if len(made) == 2:
            loading.set()
            assert release.wait(5)
        return decoder
    manager = VoiceSessions(factory)
    sid = manager.create("23357")["session_id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        creating = pool.submit(manager.create, "23358")
        assert loading.wait(5)
        try:
            response = pool.submit(manager.feed, sid, "23357", 0, PCM).result(timeout=2)
            assert response["next_sequence"] == 1
        finally:
            release.set()
        created = creating.result(timeout=5)
    manager.close(created["session_id"], "23358")
    manager.close(sid, "23357")
    assert all(decoder.closes == 1 for decoder in made)


def test_concurrent_factory_reserves_capacity_before_loading_decoder():
    loading, release = threading.Event(), threading.Event()
    first = ManagedRecognizer([])
    second = ManagedRecognizer([])
    count = [0]
    def factory():
        count[0] += 1
        if count[0] == 1:
            loading.set()
            assert release.wait(5)
            return first
        return second
    manager = VoiceSessions(factory, max_sessions=1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        creating = pool.submit(manager.create, "23357")
        assert loading.wait(5)
        try:
            with pytest.raises(HTTPException) as error:
                manager.create("23358")
            assert error.value.status_code == 503 and count[0] == 1
        finally:
            release.set()
        winner = creating.result(timeout=5)
    assert first.closes == 0 and second.closes == 0
    assert list(manager.sessions) == [winner["session_id"]]
    manager.close(winner["session_id"], "23357")


def test_lost_creation_response_can_be_cancelled_before_factory_returns():
    entered, release = threading.Event(), threading.Event()
    decoder = ManagedRecognizer([])
    sid = "a" * 32
    def factory():
        entered.set()
        assert release.wait(2)
        return decoder
    manager = VoiceSessions(factory, per_driver=1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        creating = pool.submit(manager.create, "d", None, sid)
        assert entered.wait(1)
        try:
            assert manager.close(sid, "d") == {"status": "closed"}
            assert manager.close(sid, "d") == {"status": "closed"}
            assert manager.pending[sid]['cancelled']
        finally:
            release.set()
        with pytest.raises(HTTPException) as error:
            creating.result(timeout=2)
    assert error.value.status_code == 409 and decoder.closes == 1
    assert not manager.sessions and not manager.pending


def test_cancel_before_post_arrives_prevents_orphan_and_is_driver_scoped():
    manager = VoiceSessions(lambda: ManagedRecognizer([]))
    cancelled = "b" * 32
    manager.close(cancelled, "d")
    with pytest.raises(HTTPException) as error:
        manager.create("d", client_session_id=cancelled)
    assert error.value.status_code == 409 and not manager.sessions
    current = manager.create("d")["session_id"]
    manager.close(cancelled, "d")
    assert current in manager.sessions
    with pytest.raises(HTTPException) as error:
        manager.close(current, "other")
    assert error.value.status_code == 404 and current in manager.sessions
    manager.close(current, "d")


def test_retired_connection_cannot_publish_after_new_owner_connects():
    entered, release = threading.Event(), threading.Event()
    decoders = []
    def factory():
        item = ManagedRecognizer([])
        decoders.append(item)
        if len(decoders) == 1:
            entered.set()
            assert release.wait(2)
        return item
    manager = VoiceSessions(factory, per_driver=1)
    manager.retire_driver("d", owner="old-connection")
    with ThreadPoolExecutor(max_workers=1) as pool:
        old = pool.submit(manager.create, "d", owner="old-connection")
        assert entered.wait(1)
        try:
            manager.retire_driver("d", owner="new-connection")
            current = manager.create("d", owner="new-connection")["session_id"]
        finally:
            release.set()
        with pytest.raises(HTTPException):
            old.result(timeout=2)
    with pytest.raises(HTTPException) as error:
        manager.create("d", owner="old-connection")
    assert error.value.status_code == 401
    assert list(manager.sessions) == [current] and decoders[0].closes == 1
    manager.close(current, "d")


def test_voice_http_accepts_client_identity_and_idempotent_cancel():
    app = FastAPI()
    manager = VoiceSessions(lambda: ManagedRecognizer([]))
    register_voice_routes(app, lambda: "d", manager=manager)
    sid = "c" * 32
    with TestClient(app) as client:
        response = client.post("/me/voice/sessions", json={"client_session_id": sid})
        assert response.status_code == 200 and response.json()["session_id"] == sid
        assert client.delete("/me/voice/sessions/" + sid).status_code == 200
        assert client.delete("/me/voice/sessions/" + sid).status_code == 200
        assert client.post("/me/voice/sessions", json={"client_session_id": sid}).status_code == 409


def test_close_detaches_busy_decoder_without_exceeding_resource_capacity():
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    class BusyDecoder(ManagedRecognizer):
        def AcceptWaveform(self, audio):
            entered.set()
            assert release.wait(2)
            return super().AcceptWaveform(audio)
        def close(self):
            super().close()
            closed.set()
    decoder = BusyDecoder([(False, '')])
    manager = VoiceSessions(lambda: decoder, max_sessions=1, per_driver=1)
    sid = manager.create('d')['session_id']
    with ThreadPoolExecutor(max_workers=2) as pool:
        feeding = pool.submit(manager.feed, sid, 'd', 0, PCM)
        assert entered.wait(1)
        try:
            assert pool.submit(manager.close, sid, 'd').result(timeout=.5) == {'status': 'closed'}
            assert sid not in manager.sessions and sid in manager.retiring
            with pytest.raises(HTTPException) as error:
                manager.create('other')
            assert error.value.status_code == 503  # The native resource is still counted.
        finally:
            release.set()
        with pytest.raises(HTTPException) as error:
            feeding.result(timeout=2)
        assert error.value.status_code == 404
    assert closed.wait(2) and decoder.closes == 1


def test_optional_diagnostics_are_bounded_metadata_and_retries_remain_identical():
    decoder = ManagedRecognizer([(False, "эй драйви")])
    decoder.diagnostics = lambda: {"engine": "hybrid", "pending": bool(decoder.calls),
        "inference_ms": 4.5, "pcm": b"private", "transcript": "private",
        "nested": {"text": "private", "mode": "wake"}}
    manager = VoiceSessions(lambda: decoder)
    created = manager.create("23357")
    assert created["diagnostics"] == {"engine": "hybrid", "pending": False,
        "inference_ms": 4.5, "nested": {"mode": "wake"}}
    result = manager.feed(created["session_id"], "23357", 0, PCM)
    assert result["diagnostics"]["pending"] is True
    decoder.diagnostics = lambda: {"engine": "changed"}
    assert manager.feed(created["session_id"], "23357", 0, PCM) == result


def test_register_uses_hybrid_factory_and_does_not_require_optional_methods(monkeypatch):
    module = ModuleType("driver_demand.backend.voice_recognition")
    paths = []
    def create_recognizer_factory(path):
        paths.append(path)
        return lambda: FakeRecognizer([(True, "эй драйви где ждать")])
    module.create_recognizer_factory = create_recognizer_factory
    monkeypatch.setitem(sys.modules, module.__name__, module)
    app = FastAPI()
    register_voice_routes(app, lambda: "23357", model_path="local-model")
    assert paths == ["local-model"]
    with TestClient(app) as client:
        created = client.post("/me/voice/sessions", json={}).json()
        assert "diagnostics" not in created
        result = client.post(f"/me/voice/sessions/{created['session_id']}/audio?sequence=0",
                             content=PCM, headers={"Content-Type": "audio/pcm"})
        assert result.json()["command"] == "где ждать"
        assert client.delete(f"/me/voice/sessions/{created['session_id']}").status_code == 200


def test_shutdown_closes_sessions_and_shared_factory_exactly_once():
    class Factory:
        closes = 0
        def __init__(self):
            self.created = []
        def __call__(self):
            decoder = ManagedRecognizer([])
            self.created.append(decoder)
            return decoder
        def close(self):
            self.closes += 1
    factory = Factory()
    manager = VoiceSessions(factory)
    first = manager.create("23357")["session_id"]
    manager.create("23358")
    manager.shutdown()
    manager.shutdown()
    assert factory.closes == 1 and all(decoder.closes == 1 for decoder in factory.created)
    assert not manager.sessions
    with pytest.raises(HTTPException) as error:
        manager.feed(first, "23357", 0, PCM)
    assert error.value.status_code == 404
    with pytest.raises(HTTPException) as error:
        manager.create("23357")
    assert error.value.status_code == 503 and len(factory.created) == 2


def test_shutdown_during_model_loading_releases_unpublished_recognizer():
    loading, release = threading.Event(), threading.Event()
    decoder = ManagedRecognizer([])
    class Factory:
        closes = 0
        def __call__(self):
            loading.set()
            assert release.wait(5)
            return decoder
        def close(self):
            self.closes += 1
    factory = Factory()
    manager = VoiceSessions(factory)
    with ThreadPoolExecutor(max_workers=1) as pool:
        creating = pool.submit(manager.create, "23357")
        assert loading.wait(5)
        try:
            manager.shutdown()
            assert factory.closes == 1 and not manager.sessions
        finally:
            release.set()
        with pytest.raises(HTTPException) as error:
            creating.result(timeout=5)
    assert error.value.status_code == 503 and decoder.closes == 1


@pytest.mark.parametrize("prefix", ["бери", "ставь 200", "эй драйви бери"])
def test_oversized_smart_final_cannot_execute_truncated_prefix(prefix):
    raw = prefix.ljust(500) + "не бери, я передумал"
    decoder = FakeRecognizer([(True, raw), (True, "ставь 250")])
    manager = VoiceSessions(lambda: decoder, smart_offer_validator=lambda *args: {"remaining_seconds": 20})
    sid = manager.create("23357", "offer")["session_id"]
    result = manager.feed(sid, "23357", 0, PCM)
    assert result["command"] is None and result["utterance_id"] is None
    assert result["state"] == "listening_reply"
    assert result["reason"] == "utterance_too_long" and not result["wake_detected"]
    assert len(result["heard"]) <= 500 and decoder.resets == 1
    assert "smart_reply" not in result
    assert manager.feed(sid, "23357", 0, PCM) == result
    following = manager.feed(sid, "23357", 1, PCM)
    assert following["smart_reply"] == {"action": "bid", "price": 250.0}


@pytest.mark.parametrize("earlier_wake", [None, (False, "эй драйви"), (True, "эй драйви")])
def test_oversized_final_never_opens_or_retains_a_wake_gate(earlier_wake):
    raw = "эй драйви бери".ljust(500) + "не бери, я передумал"
    results = ([earlier_wake] if earlier_wake else []) + [
        (True, raw), (True, "где ждать заказы"), (True, "эй драйви где ждать"),
    ]
    manager, sid, decoder = session(results)
    sequence = 0
    if earlier_wake:
        assert manager.feed(sid, "23357", sequence, PCM)["state"] == "listening"
        sequence += 1
    result = manager.feed(sid, "23357", sequence, PCM)
    assert result["state"] == "waiting_wake" and not result["wake_detected"]
    assert result["command"] is None and result["utterance_id"] is None
    assert result["reason"] == "utterance_too_long" and decoder.resets == 1
    assert manager.feed(sid, "23357", sequence + 1, PCM)["command"] is None
    assert manager.feed(sid, "23357", sequence + 2, PCM)["command"] == "где ждать"
