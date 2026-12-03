"""Conservative wake recovery: no trained models or external side effects."""
import json
import threading
from types import SimpleNamespace

import pytest

from driver_demand.backend import voice_recognition as vr
from driver_demand.backend.voice import VoiceSessions, direct_wake_span


class Preview:
    def __init__(self, rows=()):
        self.rows = iter(rows)
        self.current = (False, "")

    def AcceptWaveform(self, _):
        self.current = next(self.rows, (False, ""))
        return self.current[0]

    def Result(self):
        return json.dumps({"text": self.current[1]})

    def PartialResult(self):
        return json.dumps({"partial": self.current[1]})

    def Reset(self):
        pass


@pytest.mark.parametrize("phrase", [
    "он сказал эй драйви прими первый заказ",
    "я сказал ему эй драйви предложи первому 200 рублей",
    "если я скажу эй драйви заверши поездку",
    "не надо эй драйви прими заказ",
    '«Эй, драйви, прими первый заказ»',
    'Он произнёс: «Эй, драйви», прими первый заказ',
    '"Эй, драйви" прими заказ',
    "потом эй драйви прими заказ",
    "это фраза эй драйви прими заказ",
    "не эй драйви бери за 200",
])
@pytest.mark.parametrize("armed", [False, True])
def test_reported_quoted_or_meaningfully_prefixed_address_never_exposes_action(phrase, armed):
    rows = [(True, "эй драйви")] if armed else []
    rows += [(False, phrase), (True, phrase), (True, "прими первый заказ")]
    manager = VoiceSessions(lambda: Preview(rows))
    sid = manager.create("driver")['session_id']
    try:
        offset = 0
        if armed:
            manager.feed(sid, "driver", 0, bytes(6400))
            offset = 1
        partial = manager.feed(sid, "driver", offset, bytes(6400))
        assert not partial["wake_detected"] and partial["command"] is None
        final = manager.feed(sid, "driver", offset + 1, bytes(6400))
        assert final["command"] is None and final["state"] == "waiting_wake"
        assert final["reason"] == "wake_not_addressed"
        assert manager.feed(sid, "driver", offset + 2, bytes(6400))["command"] is None
    finally:
        manager.shutdown()


@pytest.mark.parametrize("prefix", ["", "Привет, ", "Здравствуй! ", "Здравствуйте, ", "Слушай, ", "Ну, ", "Пожалуйста, "])
def test_direct_live_address_with_short_greeting_preserves_the_final_command(prefix):
    text = prefix + "Эй, драйви, предложи второму заказу 350,50 рублей"
    assert direct_wake_span(text)
    manager = VoiceSessions(lambda: Preview([(True, text)]))
    sid = manager.create("driver")["session_id"]
    try:
        result = manager.feed(sid, "driver", 0, bytes(6400))
        assert result["command"] == "предложи второму заказу 350,50 рублей"
    finally:
        manager.shutdown()


@pytest.mark.parametrize("text", ["3 драйви", "Э, драйви", "драйви прими первый заказ", "эй драйвик поставь 350 на второй заказ"])
def test_suspicious_address_is_only_a_candidate_and_requires_a_complete_preview(text):
    assert vr.wake_recheck_span(text, "эй драйве")
    for preview in ("", "драйви", "эй водитель", "он сказал эй драйви", '"эй драйви"'):
        assert vr.wake_recheck_span(text, preview) is None


@pytest.mark.parametrize("text", [
    "эй драйви поставь 350", "не драйви прими", "эй водитель прими", "драйвер прими", "три драйви",
    '"3 драйви"', "он сказал драйви", "если драйви", "поставь 3 драйви", "э драйвист", "драйвикс", "a" * 501,
])
def test_candidate_does_not_match_valid_wake_or_arbitrary_prefixes(text):
    assert vr.wake_recheck_span(text, "эй драйви") is None


@pytest.mark.parametrize("verification", ["драйви", "эй водитель", "он сказал эй драйви", '«эй драйви»', ""])
def test_unconfirmed_second_final_never_promotes_preview(verification):
    text = "3 драйви поставь 350,50 на второй заказ"
    span = vr.wake_recheck_span(text, "эй драйви поставь двести на первый заказ")
    assert vr.restore_wake_prefix(text, span, verification) == text


def test_recovery_preserves_primary_final_amount_ordinal_negation_and_punctuation():
    text = "3 драйви не ставь 350,50 на 2-й выгодный заказ"
    span = vr.wake_recheck_span(text, "эй драйви ставь двести на первый заказ")
    # Neither the provisional transcript nor v3 command tail can replace v4's data.
    assert vr.restore_wake_prefix(text, span, "эй драйви ставь триста") == (
        "эй драйви не ставь 350,50 на 2-й выгодный заказ")


@pytest.mark.parametrize("secondary", ["не бери первый заказ", "нет бери первый заказ", "если выгодно бери", "потом прими заказ"])
def test_extra_negative_or_condition_in_second_final_cannot_enable_positive_command(secondary):
    text = "3 драйви бери первый заказ"
    span = vr.wake_recheck_span(text, "эй драйви бери первый заказ")
    assert vr.restore_wake_prefix(text, span, "эй драйви " + secondary) == text


class Decoder:
    def __init__(self, engine, text, clock, duration=.1, error=False):
        self.engine, self.text, self.clock = engine, text, clock
        self.duration, self.error = duration, error
        self.calls = []

    def transcribe(self, audio):
        self.calls.append(audio)
        self.clock[0] += self.duration
        if self.error:
            raise RuntimeError("recheck unavailable")
        return self.text


@pytest.fixture
def factory(monkeypatch, tmp_path):
    clock = [10.0]
    primary = Decoder("gigaam-v4", "3 драйви поставь 350 на второй заказ", clock)
    verifier = Decoder("gigaam-v3", "эй драйви поставь двести на первый заказ", clock)
    monkeypatch.setattr(vr, "CommandTranscriber", lambda name, *args: primary if name == "gigaam-v4" else verifier)
    monkeypatch.setattr(vr, "VoskRecognizerFactory", lambda *args: lambda: Preview())
    monkeypatch.setattr(vr.time, "monotonic", lambda: clock[0])
    instance = vr.QualityRecognizerFactory(engine="hybrid", root=tmp_path)
    yield SimpleNamespace(rec=instance, primary=primary, verifier=verifier, clock=clock)
    instance.close()
    if instance.worker:
        instance.worker.join(timeout=1)
        assert not instance.worker.is_alive()


def test_worker_rechecks_once_with_identical_pcm_and_exposes_only_prefix_recovery(factory):
    audio = bytes(32000)
    result = factory.rec._submit(audio, preview_text="эй драйве ставь 200").result(timeout=1)
    assert result["text"] == "эй драйви поставь 350 на второй заказ"
    assert result["wake_rechecked"] and result["wake_recovered"]
    assert len(factory.primary.calls) == len(factory.verifier.calls) == 1
    assert factory.primary.calls[0] == factory.verifier.calls[0] == vr.DECODE_PADDING + audio + vr.DECODE_PADDING
    assert result["inference_ms"] == pytest.approx(200)
    assert factory.rec.jobs.empty()


@pytest.mark.parametrize("preview", ["", "драйви", "он сказал эй драйви", '"эй драйви"'])
def test_worker_never_rechecks_without_direct_preview(factory, preview):
    result = factory.rec._submit(bytes(32000), preview_text=preview).result(timeout=1)
    assert result["text"] == factory.primary.text
    assert not result["wake_rechecked"] and not factory.verifier.calls


def test_smart_mode_does_not_apply_wake_recovery(factory):
    result = factory.rec._submit(bytes(32000), "smart_reply", "эй драйви").result(timeout=1)
    assert not factory.primary.calls and len(factory.verifier.calls) == 1
    assert not result["wake_rechecked"]


def test_full_utterance_cannot_trigger_unbounded_second_decode(factory):
    result = factory.rec._submit(bytes(32000 * 9), preview_text="эй драйви").result(timeout=1)
    assert not result["wake_rechecked"] and not factory.verifier.calls


def test_late_primary_result_does_not_start_second_decode(factory):
    factory.primary.duration = 2.8
    result = factory.rec._submit(bytes(32000), preview_text="эй драйви").result(timeout=1)
    assert not result["wake_rechecked"] and not factory.verifier.calls


def test_second_decode_keeps_four_second_total_job_budget(factory):
    factory.verifier.duration = 4.0
    with pytest.raises(TimeoutError, match="time budget"):
        factory.rec._submit(bytes(32000), preview_text="эй драйви").result(timeout=1)


def test_optional_verifier_error_fails_closed_without_using_preview_command(factory):
    factory.verifier.error = True
    result = factory.rec._submit(bytes(32000), preview_text="эй драйви поставь 200").result(timeout=1)
    assert result["text"] == factory.primary.text
    assert result["wake_rechecked"] and not result["wake_recovered"]
