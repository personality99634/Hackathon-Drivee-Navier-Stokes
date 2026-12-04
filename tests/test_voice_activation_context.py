"""Transcript grouping follows the existing gate, never speech resemblance."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

from driver_demand.backend.voice import VoiceSessions


PCM = bytes(16000)  # 500 ms, PCM16 mono 16 kHz.


class Decoder:
    def __init__(self, results, before_decode=None):
        self.results = iter(results)
        self.before_decode = before_decode
        self.current = (False, "")
        self.calls = 0
        self.resets = 0
        self.closed = False

    def AcceptWaveform(self, audio):
        self.calls += 1
        if self.before_decode:
            self.before_decode(self.calls)
        self.current = next(self.results, (False, ""))
        return self.current[0]

    def Result(self):
        return json.dumps({"text": self.current[1]})

    def PartialResult(self):
        return json.dumps({"partial": self.current[1]})

    def Reset(self):
        self.resets += 1

    def close(self):
        self.closed = True


def make_session(results, *, clock=None, smart=False, before_decode=None):
    decoder = Decoder(results, before_decode)
    kwargs = {"clock": clock} if clock else {}
    manager = VoiceSessions(lambda: decoder, **kwargs,
        smart_offer_validator=lambda driver, offer: {"remaining_seconds": 30})
    created = manager.create("driver", smart_offer_id="offer" if smart else None)
    assert created["wake_context_id"] is None
    assert created["speech_activation_id"] is None
    return manager, created["session_id"], decoder


def feed(manager, sid, sequence):
    return manager.feed(sid, "driver", sequence, PCM)


def test_standalone_address_groups_only_next_final_and_preserves_original_text():
    manager, sid, _ = make_session([
        (True, "Эй, драйви!"), (False, "прими"),
        (True, "Прими второй заказ."), (True, "покажи доходы"),
    ])
    wake = feed(manager, sid, 0)
    context = wake["speech_final_id"]
    assert wake["recognized_text"] == "Эй, драйви!"
    assert wake["wake_context_id"] == context
    assert wake["speech_activation_id"] is None and wake["command"] is None
    partial = feed(manager, sid, 1)
    assert partial["wake_context_id"] == context
    assert partial["speech_activation_id"] is None and "speech_final_id" not in partial
    request = feed(manager, sid, 2)
    assert request["recognized_text"] == "Прими второй заказ."
    assert request["command"] == "Прими второй заказ."
    assert request["speech_activation_id"] == context
    assert request["speech_final_id"] == request["utterance_id"] != context
    assert request["wake_context_id"] is None and not request["wake_confirmed"]
    unaddressed = feed(manager, sid, 3)
    assert unaddressed["command"] is None
    assert unaddressed["speech_activation_id"] is None


@pytest.mark.parametrize("earlier_address", [False, True])
def test_whole_address_and_request_never_links_earlier_activation(earlier_address):
    rows = ([(True, "Эй, драйви")] if earlier_address else []) + [
        (False, "Эй, драйви, возьми"), (True, "Эй, драйви, возьми второй заказ"),
    ]
    manager, sid, _ = make_session(rows)
    results = [feed(manager, sid, i) for i in range(len(rows))]
    request = results[-1]
    assert request["command"] == "возьми второй заказ"
    assert request["speech_final_id"] == request["utterance_id"]
    assert request["speech_activation_id"] is None and request["wake_context_id"] is None


def test_repeated_standalone_address_replaces_context_even_without_wake_detected():
    manager, sid, _ = make_session([
        (True, "Эй, драйви"), (True, "Привет, эй, драйви!"), (True, "в каком мы районе?"),
    ])
    first, repeated, request = [feed(manager, sid, i) for i in range(3)]
    assert not repeated["wake_detected"]  # Existing UI semantics are unchanged.
    assert first["wake_context_id"] != repeated["wake_context_id"]
    assert repeated["wake_context_id"] == repeated["speech_final_id"]
    assert request["speech_activation_id"] == repeated["speech_final_id"]


def test_partial_address_revised_by_final_never_creates_context():
    manager, sid, _ = make_session([
        (False, "эй драйви"), (True, "эй водитель"), (True, "прими первый заказ"),
    ])
    for i in range(3):
        result = feed(manager, sid, i)
        assert result["wake_context_id"] is None
        assert result["speech_activation_id"] is None
        assert result["command"] is None


@pytest.mark.parametrize("phrase", [
    'он сказал: эй драйви, возьми первый заказ',
    '«Эй, драйви», прими первый заказ',
])
def test_reported_or_quoted_address_clears_previous_context(phrase):
    manager, sid, _ = make_session([
        (True, "эй драйви"), (True, phrase), (True, "прими первый заказ"),
    ])
    assert feed(manager, sid, 0)["wake_context_id"]
    rejected = feed(manager, sid, 1)
    assert rejected["reason"] == "wake_not_addressed"
    assert rejected["wake_context_id"] is None and rejected["speech_activation_id"] is None
    assert feed(manager, sid, 2)["command"] is None


def test_empty_final_preserves_confirmed_window_without_linking_a_non_request():
    manager, sid, _ = make_session([
        (True, "эй драйви"), (True, ""), (True, "покажи доходы"),
    ])
    first = feed(manager, sid, 0)
    empty = feed(manager, sid, 1)
    assert empty["reason"] == "no_speech" and "speech_final_id" not in empty
    assert empty["wake_context_id"] == first["speech_final_id"]
    assert empty["speech_activation_id"] is None
    assert feed(manager, sid, 2)["speech_activation_id"] == first["speech_final_id"]


def test_wall_timeout_clears_context_and_fresh_address_starts_another():
    clock = [10.0]
    manager, sid, _ = make_session([
        (True, "эй драйви"), (True, "эй драйви"), (True, "прими второй заказ"),
    ], clock=lambda: clock[0])
    old = feed(manager, sid, 0)
    clock[0] = 25.0
    fresh = feed(manager, sid, 1)
    assert "reason" not in fresh
    assert fresh["wake_context_id"] == fresh["speech_final_id"] != old["speech_final_id"]
    assert feed(manager, sid, 2)["speech_activation_id"] == fresh["speech_final_id"]


@pytest.mark.parametrize("during_decode", [False, True])
def test_request_at_wall_deadline_does_not_link_expired_activation(during_decode):
    clock = [10.0]
    def decoding(call):
        if call == 2 and during_decode:
            clock[0] = 25.0
    manager, sid, _ = make_session([
        (True, "эй драйви"), (True, "прими второй заказ"),
    ], clock=lambda: clock[0], before_decode=decoding)
    feed(manager, sid, 0)
    clock[0] = 24.9 if during_decode else 25.0
    request = feed(manager, sid, 1)
    assert request["reason"] == "timeout" and request["command"] is None
    assert request["wake_context_id"] is None and request["speech_activation_id"] is None


def test_audio_deadline_clears_context_when_packets_arrive_faster_than_wall_time():
    manager, sid, _ = make_session(
        [(True, "эй драйви")] + [(False, "")] * 24 + [(True, "прими второй заказ")],
        clock=lambda: 10.0,
    )
    for sequence in range(25):
        feed(manager, sid, sequence)
    expired = feed(manager, sid, 25)
    assert expired["reason"] == "timeout" and expired["command"] is None
    assert expired["wake_context_id"] is None and expired["speech_activation_id"] is None


@pytest.mark.parametrize("text", ["Бери", "Эй, драйви, бери", "Ставь 200 рублей"])
def test_smart_reply_never_requires_or_produces_wake_correlation(text):
    manager, sid, _ = make_session([(True, text)], smart=True)
    result = feed(manager, sid, 0)
    assert result["command"] and result["response_mode"] == "smart_reply"
    assert result["speech_final_id"] == result["utterance_id"]
    assert result["wake_context_id"] is None and result["speech_activation_id"] is None


def test_smart_standalone_address_is_not_an_activation_for_later_reply():
    manager, sid, _ = make_session([(True, "Эй, драйви"), (True, "Бери")], smart=True)
    wake = feed(manager, sid, 0)
    assert wake["reason"] == "clarify" and wake["command"] is None
    assert wake["speech_final_id"] and wake["wake_context_id"] is None
    reply = feed(manager, sid, 1)
    assert reply["command"] == "Бери" and reply["speech_activation_id"] is None


def test_duplicate_packet_returns_same_ids_without_reopening_consumed_context():
    manager, sid, decoder = make_session([(True, "эй драйви"), (True, "прими второй заказ")])
    with ThreadPoolExecutor(max_workers=4) as pool:
        wakes = list(pool.map(lambda _: feed(manager, sid, 0), range(4)))
    assert all(value == wakes[0] for value in wakes)
    request = feed(manager, sid, 1)
    assert feed(manager, sid, 1) == request
    # A cached historical response remains identical; session state stays closed.
    assert feed(manager, sid, 0) == wakes[0]
    assert manager.sessions[sid].wake_context_id is None
    assert decoder.calls == 2


@pytest.mark.parametrize("operation", ["close", "detach", "retire", "shutdown", "idle"])
def test_retirement_clears_context_and_new_session_cannot_inherit_it(operation):
    clock = [10.0]
    manager, sid, _ = make_session([(True, "эй драйви")], clock=lambda: clock[0])
    feed(manager, sid, 0)
    old = manager.sessions[sid]
    assert old.wake_context_id
    if operation == "close":
        manager.close(sid, "driver")
    elif operation == "detach":
        detached = manager.detach(sid, "driver")
        assert detached is old and old.wake_context_id is None
        manager._dispose([detached])
    elif operation == "retire":
        manager.retire_driver("driver", owner="new-owner")
    elif operation == "shutdown":
        manager.shutdown()
    else:
        clock[0] += 91
        with pytest.raises(HTTPException) as error:
            manager._get(sid, "driver")
        assert error.value.status_code == 404
    assert old.wake_context_id is None
    if operation != "shutdown":
        fresh = manager.create("driver", owner="new-owner" if operation == "retire" else None)
        assert fresh["wake_context_id"] is None
        manager.close(fresh["session_id"], "driver")


def test_oversized_final_resets_context_without_claiming_an_executable_prefix():
    manager, sid, _ = make_session([(True, "эй драйви"), (True, "прими первый заказ " * 40)])
    feed(manager, sid, 0)
    rejected = feed(manager, sid, 1)
    assert rejected["reason"] == "utterance_too_long"
    assert rejected["command"] is None and "speech_final_id" not in rejected
    assert rejected["wake_context_id"] is None and rejected["speech_activation_id"] is None
