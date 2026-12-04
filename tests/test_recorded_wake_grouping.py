"""One addressed request in the public CSV, without losing raw ASR evidence."""
from collections import OrderedDict
from types import SimpleNamespace
import threading
import time

import pytest

from driver_demand.backend import recorded_voice
from driver_demand.backend.recorded_voice import RecordedVoiceCapture
from test_recorded_assistant import service, log_rows
from test_recorded_shift import folder


class Clock:
    def __init__(self):
        self.seconds = 0.0

    def __call__(self):
        return self.seconds


class ScriptedSessions:
    """Packet retries return the original final, as VoiceSessions does."""
    def __init__(self, clock):
        self.clock = clock
        self.sessions = {}
        self.scripts = {}

    def add(self, identity, replies, *, smart=None):
        self.sessions[identity] = SimpleNamespace(
            session_id=identity, driver='driver', next_sequence=0, closed=False,
            smart_offer_id=smart, lock=threading.RLock(), recognizer=None,
            retired_result=None, wake_context_id=None, state='waiting_wake',
            wake_confirmed=False, wake_at=0, wake_audio_at=0, audio_seconds=0,
            replies=OrderedDict(),
        )
        self.scripts[identity] = replies

    def _get(self, identity, driver):
        return self.sessions[identity]

    def feed(self, identity, driver, sequence, audio):
        session = self.sessions[identity]
        if sequence not in session.replies:
            session.next_sequence += 1
            session.audio_seconds += len(audio) / 32000
            result = dict(self.scripts[identity][sequence])
            result.setdefault('response_mode', 'smart_reply' if session.smart_offer_id else 'wake')
            session.replies[sequence] = result
            session.wake_context_id = result.get('wake_context_id')
            session.wake_confirmed = result.get('wake_confirmed', False)
            session.state = result.get('state', 'waiting_wake')
            if session.wake_confirmed:
                session.wake_at = self.clock()
                session.wake_audio_at = session.audio_seconds
        return dict(session.replies[sequence])

    def detach(self, identity, driver):
        session = self.sessions.pop(identity, None)
        if session is not None:
            session.closed = True
            session.wake_context_id = None
        return session

    def _dispose(self, sessions, finalizer):
        for session in sessions:
            finalizer(session)


class AssistantSpy:
    def __init__(self):
        self.events = OrderedDict()
        self.fragments = OrderedDict()

    def capture(self, event, text, command, real_ms, **kwargs):
        value = (text, command, real_ms, kwargs)
        assert event not in self.events or self.events[event] == value, 'A replay changed a committed transcript'
        self.events.setdefault(event, value)

    def capture_fragment(self, event, text, real_ms, **kwargs):
        value = (text, real_ms, kwargs)
        assert event not in self.fragments or self.fragments[event] == value
        self.fragments.setdefault(event, value)


def wake(identity='wake-1', *, sequence=0, text='Эй, драйви!'):
    return {'speech_final_id': identity, 'recognized_text': text, 'command': None,
            'speech_end_audio_s': sequence * .2 + .15, 'state': 'listening',
            'wake_confirmed': True, 'wake_provisional': False, 'wake_detected': True,
            'wake_context_id': identity, 'speech_activation_id': None}


def command(identity='query-1', *, sequence=1, activation='wake-1', text='Бери!', parsed='бери'):
    return {'speech_final_id': identity, 'recognized_text': text, 'command': parsed,
            'speech_end_audio_s': sequence * .2 + .15, 'state': 'waiting_wake',
            'wake_confirmed': False, 'wake_context_id': None, 'speech_activation_id': activation}


def setup(replies, *, smart=None):
    clock = Clock()
    sessions = ScriptedSessions(clock)
    sessions.add('session-a', replies, smart=smart)
    assistant = AssistantSpy()
    capture = RecordedVoiceCapture(sessions, assistant)
    return capture, sessions, assistant, clock, time.time()*1000 - 5000


def feed(capture, start, sequence, session='session-a'):
    return capture.feed(session, 'driver', sequence, bytes(6400), start+sequence*200, 20)


def test_standalone_wake_and_request_commit_one_verbatim_request_at_query_end():
    capture, sessions, assistant, clock, start = setup([wake(), command()])
    first = feed(capture, start, 0)
    assert first['recognized_text'] == 'Эй, драйви!' and first.get('command') is None
    assert assistant.events == {}
    clock.seconds = 2
    result = feed(capture, start, 1)
    assert result['recognized_text'] == 'Бери!' and result['command'] == 'бери'
    assert result['speech_event_id'] == 'query-1'
    assert list(assistant.events) == ['query-1']
    text, parsed, ended, meta = assistant.events['query-1']
    assert text == 'Эй, драйви! Бери!' and parsed == 'бери'
    assert ended == pytest.approx(start+350)
    assert meta['uncertainty_ms'] == 52
    assert [value[0] for value in assistant.fragments.values()] == ['Эй, драйви!', 'Бери!']


def test_one_final_contains_wake_and_request_without_buffering():
    capture, sessions, assistant, clock, start = setup([
        command(sequence=0, activation=None, text='Эй, драйви, возьми второй заказ.', parsed='возьми второй заказ')])
    result = feed(capture, start, 0)
    assert result['command'] == 'возьми второй заказ'
    assert list(assistant.events) == ['query-1']
    assert assistant.events['query-1'][0] == result['recognized_text']
    assert assistant.events['query-1'][2] == pytest.approx(start+150)


@pytest.mark.parametrize('reply', [
    command(sequence=0, activation=None, text='Ставь двести рублей.', parsed='ставь двести рублей'),
    wake(sequence=0),
])
def test_smart_reply_is_recorded_immediately_without_wake_buffer(reply):
    capture, sessions, assistant, clock, start = setup([reply], smart='smart-order-001')
    result = feed(capture, start, 0)
    event, = assistant.events.values()
    assert event[0] == reply['recognized_text'] and event[2] == pytest.approx(start+150)
    assert event[3]['reply_utterance_id'] == 'smart-order-001'
    assert result['recognized_text'] == reply['recognized_text']


def test_unconfirmed_wake_text_is_not_held_or_assigned_to_next_request():
    unconfirmed = dict(wake(), wake_confirmed=False, wake_context_id=None, state='waiting_wake')
    capture, sessions, assistant, clock, start = setup([unconfirmed, command(activation=None)])
    feed(capture, start, 0)
    assert list(assistant.events) == ['wake-1']
    feed(capture, start, 1)
    assert [row[0] for row in assistant.events.values()] == ['Эй, драйви!', 'Бери!']


def test_expired_wake_is_preserved_once_and_cannot_join_later_command():
    capture, sessions, assistant, clock, start = setup([wake(), command()])
    feed(capture, start, 0)
    clock.seconds = 14.99
    capture.tick()
    assert not assistant.events
    clock.seconds = 15
    capture.tick()
    capture.tick()
    assert list(assistant.events) == ['wake-1']
    feed(capture, start, 1)
    assert [row[0] for row in assistant.events.values()] == ['Эй, драйви!', 'Бери!']


def test_repeated_activation_preserves_previous_wake_and_groups_only_new_activation():
    capture, sessions, assistant, clock, start = setup([
        wake(), wake('wake-2', sequence=1, text='Эй, драйве.'),
        command(sequence=2, activation='wake-2')])
    feed(capture, start, 0)
    clock.seconds = 2
    feed(capture, start, 1)
    assert list(assistant.events) == ['wake-1']
    clock.seconds = 3
    feed(capture, start, 2)
    assert assistant.events['query-1'][0] == 'Эй, драйве. Бери!'
    assert assistant.events['query-1'][2] == pytest.approx(start+550)


def test_activation_ids_and_pending_wakes_never_cross_sessions():
    capture, sessions, assistant, clock, start = setup([wake(), command()])
    sessions.add('session-b', [command('query-b', sequence=0, activation='wake-1', text='Пропусти.', parsed='пропусти')])
    feed(capture, start, 0)
    feed(capture, start, 0, 'session-b')
    assert assistant.events['query-b'][0] == 'Пропусти.'
    feed(capture, start, 1)
    assert assistant.events['query-1'][0] == 'Эй, драйви! Бери!'


def test_different_activation_in_same_session_never_borrows_pending_wake():
    capture, sessions, assistant, clock, start = setup([wake(), command(activation='different-wake')])
    feed(capture, start, 0)
    feed(capture, start, 1)
    capture.tick(force=True)
    assert assistant.events['query-1'][0] == 'Бери!'
    assert assistant.events['wake-1'][0] == 'Эй, драйви!'


def test_packet_retries_cannot_change_grouped_text_or_rearm_consumed_wake():
    capture, sessions, assistant, clock, start = setup([wake(), command()])
    feed(capture, start, 0)
    feed(capture, start, 0)
    first = feed(capture, start, 1)
    again = feed(capture, start, 1)
    feed(capture, start, 0)
    capture.tick(force=True)
    assert first['speech_event_id'] == again['speech_event_id'] == 'query-1'
    assert list(assistant.events) == ['query-1']
    assert len(assistant.fragments) == 2


@pytest.mark.parametrize('finish', ['close', 'end'])
def test_isolated_wake_is_preserved_on_session_close_or_run_end(finish):
    capture, sessions, assistant, clock, start = setup([wake()])
    feed(capture, start, 0)
    if finish == 'close':
        capture.close('session-a', 'driver')
        capture.close('session-a', 'driver')
    else:
        capture.tick(force=True)
        capture.tick(force=True)
    assert list(assistant.events) == ['wake-1']
    assert assistant.events['wake-1'][0] == 'Эй, драйви!'
    assert assistant.events['wake-1'][2] == pytest.approx(start+150)


def test_close_tail_joins_same_activation_without_executing_a_command():
    pending_audio = {'state': 'listening', 'wake_confirmed': True, 'wake_context_id': 'wake-1'}
    capture, sessions, assistant, clock, start = setup([wake(), pending_audio])
    feed(capture, start, 0)
    clock.seconds = 2
    feed(capture, start, 1)
    session = sessions.sessions['session-a']
    session.retired_result = {'text': 'Бери.', 'speech_end_audio_s': .35}
    capture.close('session-a', 'driver')
    event, = assistant.events.values()
    assert event[0] == 'Эй, драйви! Бери.'
    assert event[1] is None
    assert event[2] == pytest.approx(start+350)


def test_close_tail_after_audio_gate_expiry_keeps_wake_and_query_separate():
    pending_audio = {'state': 'listening', 'wake_confirmed': True, 'wake_context_id': 'wake-1'}
    capture, sessions, assistant, clock, start = setup([wake(), pending_audio])
    feed(capture, start, 0)
    feed(capture, start, 1)
    session = sessions.sessions['session-a']
    session.audio_seconds = 12.2  # Original activation was at audio position .2.
    session.retired_result = {'text': 'Бери.', 'speech_end_audio_s': .35}
    capture.close('session-a', 'driver')
    assert [event[0] for event in assistant.events.values()] == ['Эй, драйви!', 'Бери.']
    assert all(event[1] is None for event in assistant.events.values())


def test_smart_close_tail_keeps_offer_context_and_original_timestamp():
    capture, sessions, assistant, clock, start = setup([{}], smart='smart-order-001')
    feed(capture, start, 0)
    sessions.sessions['session-a'].retired_result = {'text': 'Ставь двести.', 'speech_end_audio_s': .15}
    capture.close('session-a', 'driver')
    event, = assistant.events.values()
    assert event[0] == 'Ставь двести.' and event[1] is None
    assert event[2] == pytest.approx(start+150)
    assert event[3]['reply_utterance_id'] == 'smart-order-001'


def test_grouped_log_keeps_resolved_order_and_end_of_request_timestamp(service, monkeypatch):
    assistant, timer, _ = service
    timer.seconds = 1
    monkeypatch.setattr(recorded_voice.time, 'time', lambda: timer.wall().timestamp())
    clock = Clock()
    sessions = ScriptedSessions(clock)
    sessions.add('session-a', [wake(), command(text='Ставь двести рублей.', parsed='ставь двести рублей')])
    capture = RecordedVoiceCapture(sessions, assistant)
    start = assistant.wall_ms()-400
    feed(capture, start, 0)
    assert log_rows(assistant) == []
    feed(capture, start, 1)
    assert log_rows(assistant) == []
    result = assistant.command({'speech_event_id': 'query-1', 'context': {
        'run_id': assistant.runtime.run_id, 'selected_order_id': '001'}})
    assert result['order_id'] == '001'
    row, = log_rows(assistant)
    assert row['text'] == 'Эй, драйви! Ставь двести рублей.'
    assert row['order_id'] == '001' and row['bid'] == '200'
    assert row['real_ts'] == '2026-12-04 12:00:00.950'
    assert row['ts'] == '2025-12-10 12:00:00'
