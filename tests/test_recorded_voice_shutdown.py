"""Shutdown drains measured speech tails before closing their shared decoder."""
from concurrent.futures import Future, ThreadPoolExecutor
import json
import threading
import time

import pytest
from fastapi import HTTPException

from driver_demand.backend.recorded_voice import RecordedVoiceCapture, RecordedVoiceSessions
from test_recorded_assistant import service, log_rows
from test_recorded_shift import folder


class Assistant:
    def __init__(self):
        self.events = []

    def capture(self, event, text, command, real_ms, **kwargs):
        self.events.append((event, text, command, real_ms, kwargs))


class PendingDecoder:
    def __init__(self):
        self.speech_frames = 0
        self.pending = None
        self.future = Future()
        self.tail_entered = threading.Event()
        self.closed = threading.Event()
        self.packets = 0

    def AcceptWaveform(self, audio):
        if len(audio) == 32000:
            self.tail_entered.set()
            return False
        if not audio:
            return self.future.done() and not self.future.cancelled()
        self.packets += 1
        if self.packets == 1:
            return True
        self.speech_frames = 4
        self.pending = (self.future, 0, 0)
        return False

    def Result(self):
        if self.packets == 1:
            return json.dumps({'text': 'Эй, драйви', 'speech_end_audio_s': .15})
        return json.dumps({'text': 'бери', 'speech_end_audio_s': .35})

    def PartialResult(self):
        return json.dumps({'partial': 'бери'})

    def Reset(self):
        pass

    def close(self):
        self.closed.set()


class Factory:
    def __init__(self, decoder, assistant):
        self.decoder, self.assistant = decoder, assistant
        self.closed = threading.Event()
        self.events_at_close = None

    def __call__(self):
        return self.decoder

    def close(self):
        self.events_at_close = list(getattr(self.assistant, 'events', []))
        self.closed.set()
        self.decoder.future.cancel()


def pending_activation(*, assistant=None, with_tail=True):
    assistant, decoder, clock = assistant or Assistant(), PendingDecoder(), [0.0]
    factory = Factory(decoder, assistant)
    sessions = RecordedVoiceSessions(factory, clock=lambda: clock[0], idle_ttl=1)
    capture = RecordedVoiceCapture(sessions, assistant)
    sid = sessions.create('driver')['session_id']
    start = time.time() * 1000 - 1000
    wake = capture.feed(sid, 'driver', 0, bytes(6400), start, 20)
    assert wake['wake_confirmed']
    if with_tail:
        capture.feed(sid, 'driver', 1, bytes(6400), start + 200, 20)
    if isinstance(assistant, Assistant):
        assert not assistant.events
    return assistant, decoder, factory, sessions, capture, sid, start, clock


def test_shutdown_waits_for_pending_tail_and_held_wake_before_factory_close():
    assistant, decoder, factory, sessions, capture, sid, start, clock = pending_activation()
    with ThreadPoolExecutor(max_workers=1) as pool:
        closing = pool.submit(sessions.shutdown, finalizer_timeout=1)
        try:
            assert decoder.tail_entered.wait(.5)
            assert not factory.closed.is_set()
            decoder.future.set_result({})
            closing.result(timeout=2)
        finally:
            if not decoder.future.done():
                decoder.future.set_result({})
    assert decoder.closed.is_set() and factory.closed.is_set()
    assert not sessions.retiring and sid not in capture.streams
    assert len(factory.events_at_close) == 1
    _, text, command, real_ms, _ = factory.events_at_close[0]
    assert text == 'Эй, драйви бери' and command is None
    assert real_ms == pytest.approx(start + 350)


def test_shutdown_waits_for_already_retiring_idle_cleanup():
    assistant, decoder, factory, sessions, capture, sid, start, clock = pending_activation()
    clock[0] = 2
    with pytest.raises(HTTPException):
        sessions._get(sid, 'driver')
    assert decoder.tail_entered.wait(.5)
    assert sid in sessions.retiring and not sessions.sessions
    with ThreadPoolExecutor(max_workers=1) as pool:
        closing = pool.submit(sessions.shutdown, finalizer_timeout=1)
        try:
            time.sleep(.025)
            assert not factory.closed.is_set()
            decoder.future.set_result({})
            closing.result(timeout=2)
        finally:
            if not decoder.future.done():
                decoder.future.set_result({})
    assert not sessions.retiring
    assert [row[1] for row in factory.events_at_close] == ['Эй, драйви бери']


@pytest.mark.parametrize('timeout', [0, .05])
def test_shutdown_wait_is_bounded_even_with_frozen_simulation_clock(timeout):
    assistant, decoder, factory, sessions, capture, sid, start, clock = pending_activation()
    started = time.monotonic()
    sessions.shutdown(finalizer_timeout=timeout)
    elapsed = time.monotonic() - started
    assert elapsed < .75
    assert factory.closed.is_set()
    assert decoder.closed.wait(2)
    assert clock[0] == 0
    # Factory cancellation is diagnostic, not invented recognized tail speech.
    assert [row[1] for row in assistant.events] == ['Эй, драйви']


@pytest.mark.parametrize('timeout', [-1, float('inf'), float('nan')])
def test_invalid_shutdown_timeout_rejected_before_shutdown(timeout):
    factory = Factory(PendingDecoder(), Assistant())
    sessions = RecordedVoiceSessions(factory)
    with pytest.raises(ValueError):
        sessions.shutdown(finalizer_timeout=timeout)
    assert not sessions.closed and not factory.closed.is_set()


def test_finished_run_drains_wake_and_pending_command_without_closing_factory():
    assistant, decoder, factory, sessions, capture, sid, start, clock = pending_activation()
    started = time.monotonic()
    capture.finish_run()
    assert time.monotonic() - started < .5
    assert decoder.tail_entered.wait(.5)
    assert not factory.closed.is_set() and not assistant.events
    terminal_owner = sessions.driver_owners['driver']
    capture.finish_run()
    assert sessions.driver_owners['driver'] == terminal_owner
    try:
        with pytest.raises(HTTPException) as error:
            sessions.create('driver', owner='expired-connection')
        assert error.value.status_code == 401
    finally:
        decoder.future.set_result({})
    assert decoder.closed.wait(2)
    assert not factory.closed.is_set()
    assert len(assistant.events) == 1
    assert assistant.events[0][1:3] == ('Эй, драйви бери', None)
    assert assistant.events[0][3] == pytest.approx(start + 350)
    sessions.shutdown(finalizer_timeout=.5)


def test_finished_run_persists_orphan_wake_once():
    assistant, decoder, factory, sessions, capture, sid, start, clock = pending_activation(with_tail=False)
    capture.finish_run()
    assert decoder.closed.wait(2)
    capture.finish_run()
    assert len(assistant.events) == 1
    assert assistant.events[0][1:3] == ('Эй, драйви', None)
    assert assistant.events[0][3] == pytest.approx(start + 150)
    assert not factory.closed.is_set()
    sessions.shutdown()


def test_finished_run_rejects_late_create_for_client_between_voice_sessions():
    factory = Factory(PendingDecoder(), Assistant())
    sessions = RecordedVoiceSessions(factory)
    capture = RecordedVoiceCapture(sessions, Assistant())
    sessions.retire_driver('driver', owner='connected-client')
    capture.finish_run()
    with pytest.raises(HTTPException) as error:
        sessions.create('driver', owner='connected-client')
    assert error.value.status_code == 401
    assert not factory.closed.is_set()
    sessions.shutdown()


def test_csv_finish_boundary_preserves_one_grouped_request_row(service, monkeypatch):
    svc, timer, _ = service
    timer.seconds = 599.7
    monkeypatch.setattr('driver_demand.backend.recorded_voice.time.time', lambda: svc.wall_ms() / 1000)
    _, decoder, factory, sessions, capture, sid, start, clock = pending_activation(assistant=svc)
    assert log_rows(svc) == []
    timer.seconds = 600
    assert svc.runtime.snapshot()['status'] == 'finished'
    capture.finish_run()
    assert decoder.tail_entered.wait(.5)
    svc.tick()
    assert log_rows(svc) == []
    decoder.future.set_result({})
    assert decoder.closed.wait(2)
    rows = log_rows(svc)
    assert len(rows) == 1
    assert rows[0]['speaker'] == 'driver'
    assert rows[0]['text'] == 'Эй, драйви бери'
    assert rows[0]['action'] == 'command'
    event = next(iter(svc.speech_events.values()))
    assert event['real'].timestamp() * 1000 == pytest.approx(start + 350)
    assert event['command'] is None  # close-tail logging can never execute an action
    assert not factory.closed.is_set()
    sessions.shutdown(finalizer_timeout=.5)
