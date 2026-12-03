from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import time
import json
import threading

import pytest
from fastapi import HTTPException

from driver_demand.backend.recorded_voice import RecordedVoiceCapture, RecordedVoiceSessions


class Sessions:
    def __init__(self):
        self.session = SimpleNamespace(next_sequence=0)
        self.replies = {}
    def _get(self, session, driver): return self.session
    def feed(self, session, driver, sequence, audio):
        if sequence not in self.replies:
            self.session.next_sequence += 1
            self.replies[sequence] = ({'speech_final_id': 'phrase1', 'recognized_text': 'Эй, драйви, бери!',
                                     'command': 'бери', 'speech_end_audio_s': .15}
                                    if sequence == 1 else {})
        return self.replies[sequence].copy()
    def close(self, session, driver): return {'status': 'closed'}


class Assistant:
    def __init__(self): self.events = {}
    def capture(self, event, text, command, real_ms, **kwargs):
        self.events.setdefault(event, (text, command, real_ms, kwargs))


def test_speech_end_uses_capture_not_asr_arrival_and_retry_is_idempotent():
    sessions, assistant = Sessions(), Assistant()
    capture = RecordedVoiceCapture(sessions, assistant)
    first = time.time()*1000-2500
    capture.feed('s', 'd', 0, bytes(6400), first, 20)
    result = capture.feed('s', 'd', 1, bytes(6400), first+200, 20)
    again = capture.feed('s', 'd', 1, bytes(6400), first+200, 20)
    assert result['speech_event_id'] == again['speech_event_id'] == 'phrase1'
    assert result['speech_end_epoch_ms'] == pytest.approx(first+150)
    assert len(assistant.events) == 1
    assert assistant.events['phrase1'][0] == 'Эй, драйви, бери!'
    with pytest.raises(HTTPException):
        capture.feed('s', 'd', 1, bytes(6400), first+201, 20)


def test_uncalibrated_audio_is_rejected_without_processing():
    sessions = Sessions()
    capture = RecordedVoiceCapture(sessions, Assistant())
    for bad in (None, float('nan'), time.time()*1000+10000):
        with pytest.raises(HTTPException):
            capture.feed('s', 'd', 0, bytes(6400), bad, 20)
    assert sessions.session.next_sequence == 0


def test_invalid_pcm_cannot_shift_sample_clock():
    sessions, assistant = Sessions(), Assistant()
    capture = RecordedVoiceCapture(sessions, assistant)
    first = time.time()*1000-2500
    for data in (b'', b'1', bytes(64002)):
        with pytest.raises(HTTPException):
            capture.feed('s', 'd', 0, data, first, 20)
    assert not capture.streams
    capture.feed('s', 'd', 0, bytes(6400), first, 20)
    result = capture.feed('s', 'd', 1, bytes(6400), first+200, 20)
    assert result['speech_end_epoch_ms'] == pytest.approx(first+150)


def test_close_flush_logs_tail_without_executing_expired_command():
    assistant = Assistant()
    closed = threading.Event()
    decoder = SimpleNamespace(speech_frames=4, pending=None,
        AcceptWaveform=lambda data: len(data) == 32000,
        PartialResult=lambda: '{"partial":""}',
        Result=lambda: '{"text":"бери","speech_end_audio_s":0.15}', close=closed.set)
    sessions = RecordedVoiceSessions(lambda: decoder)
    sid = sessions.create('d')['session_id']
    capture = RecordedVoiceCapture(sessions, assistant)
    first = time.time()*1000-2500
    capture.feed(sid, 'd', 0, bytes(6400), first, 20)
    capture.close(sid, 'd')
    assert closed.wait(2)
    assert len(assistant.events) == 1
    value = next(iter(assistant.events.values()))
    assert value[0] == 'бери' and value[1] is None
    assert value[2] == pytest.approx(first+150)


def test_slow_close_flush_releases_driver_slot_before_decoder_finishes():
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    def accept(data):
        if len(data) == 32000:
            entered.set()
            assert release.wait(2)
        return False
    first = SimpleNamespace(speech_frames=4, pending=None, AcceptWaveform=accept,
                            PartialResult=lambda: '{"partial":""}', close=closed.set)
    next_decoder = SimpleNamespace(close=lambda: None)
    made = iter([first, next_decoder])
    sessions = RecordedVoiceSessions(lambda: next(made), per_driver=1)
    capture = RecordedVoiceCapture(sessions, Assistant())
    old = sessions.create('d')['session_id']
    capture.feed(old, 'd', 0, bytes(6400), time.time()*1000-1000, 20)
    try:
        assert capture.close(old, 'd') == {'status': 'closed'}
        assert entered.wait(1)
        assert old not in sessions.sessions and old in sessions.retiring
        current = sessions.create('d')['session_id']
        assert capture.close(old, 'd') == {'status': 'closed'}
        assert current in sessions.sessions
    finally:
        release.set()
    assert closed.wait(2)
    capture.close(current, 'd')


def test_idle_retirement_also_removes_recorded_sample_ranges():
    tick, closed = [0], threading.Event()
    decoder = SimpleNamespace(speech_frames=0, AcceptWaveform=lambda data: False,
                              PartialResult=lambda: '{"partial":""}', close=closed.set)
    sessions = RecordedVoiceSessions(lambda: decoder, clock=lambda: tick[0], idle_ttl=1)
    capture = RecordedVoiceCapture(sessions, Assistant())
    old = sessions.create('d')['session_id']
    capture.feed(old, 'd', 0, bytes(6400), time.time()*1000-1000, 20)
    tick[0] = 2
    with pytest.raises(HTTPException):
        sessions._get(old, 'd')
    assert closed.wait(2)
    assert old not in capture.streams


def test_close_during_final_packet_logs_spoken_tail_without_returning_command():
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    def accept(data):
        entered.set()
        assert release.wait(2)
        return True
    decoder = SimpleNamespace(speech_frames=0, AcceptWaveform=accept,
        Result=lambda: json.dumps({'text': 'эй драйви бери', 'speech_end_audio_s': .15}), close=closed.set)
    sessions = RecordedVoiceSessions(lambda: decoder)
    assistant = Assistant()
    capture = RecordedVoiceCapture(sessions, assistant)
    sid = sessions.create('d')['session_id']
    first = time.time()*1000-1000
    with ThreadPoolExecutor(max_workers=1) as pool:
        feeding = pool.submit(capture.feed, sid, 'd', 0, bytes(6400), first, 20)
        assert entered.wait(1)
        try:
            capture.close(sid, 'd')
        finally:
            release.set()
        with pytest.raises(HTTPException) as error:
            feeding.result(timeout=2)
        assert error.value.status_code == 404
    assert closed.wait(2)
    assert len(assistant.events) == 1
    value = next(iter(assistant.events.values()))
    assert value[0] == 'эй драйви бери' and value[1] is None
    assert value[2] == pytest.approx(first + 150)


def test_recognition_grace_does_not_change_offer_deadline():
    now = [30.1]
    manager = RecordedVoiceSessions(lambda: None, clock=lambda: now[0])
    session = SimpleNamespace(reply_deadline=30, audio_seconds=30.1, closed=False,
                              replies={}, released=True)
    manager._check_smart_deadline(session, 'd')
    assert session.reply_deadline == 30
    now[0] = 32
    with pytest.raises(HTTPException):
        manager._check_smart_deadline(session, 'd')
