"""Playback receipts preserve spoken text and the original start, not HTTP time."""
import json

import pytest
from fastapi.testclient import TestClient

from driver_demand.backend.recorded_shift import RecordedShiftError
from driver_demand.recorded_server import create_recorded_app
from test_recorded_assistant import service, log_rows, Model, Speech, Factory
from test_recorded_shift import folder, runtime


def enqueue(svc, text='Ставлю 200 рублей.', **kwargs):
    return svc._enqueue(text, svc.runtime.snapshot(), order='001', bid=200, **kwargs)['utterance_id']


def test_finish_commits_once_using_start_time_not_receipt_time(service):
    svc, timer, _ = service
    identity = enqueue(svc)
    timer.seconds = 1.125
    svc.speech_start(identity, svc.wall_ms())
    assert log_rows(svc) == []  # Starting WAV doesn't prove the entire sentence.
    timer.seconds = 8
    result = svc.speech_finish(identity, completed=True, playback_position_ms=2400)
    assert result['logged']
    assert svc.speech_finish(identity, completed=True, playback_position_ms=2400)['duplicate']
    row, = log_rows(svc)
    assert row['text'] == 'Ставлю 200 рублей.' and row['bid'] == '200'
    assert row['ts'] == '2025-12-10 12:00:01'
    assert row['real_ts'] == '2026-12-04 12:00:01.125'
    with pytest.raises(RecordedShiftError):
        svc.speech_finish(identity, completed=False, playback_position_ms=300)


@pytest.mark.parametrize('prefix,bid', [('Ставлю', ''), ('Ставлю 200', '200'), ('Ставлю 200 рублей.', '200')])
def test_interrupted_audio_uses_only_timed_prefix_and_pronounced_bid(service, monkeypatch, prefix, bid):
    svc, timer, _ = service
    text = 'Ставлю 200 рублей. Жду ответа.'
    identity = enqueue(svc, text)
    calls = []
    def spoken_prefix(path, original, position):
        calls.append((path, original, position))
        return prefix
    monkeypatch.setattr(svc.synthesizer, 'spoken_prefix', spoken_prefix, raising=False)
    timer.seconds = 1
    svc.speech_start(identity, svc.wall_ms())
    timer.seconds = 3
    svc.speech_finish(identity, completed=False, playback_position_ms=500)
    row, = log_rows(svc)
    assert row['text'] == prefix and row['bid'] == bid
    assert row['order_id'] == '001'
    assert calls == [(svc.synthesizer.path, text, 500)]


@pytest.mark.parametrize('position', [None, 0, 100])
def test_unconfirmed_interrupted_text_is_diagnostic_not_invented_speech(service, position):
    svc, timer, _ = service
    identity = enqueue(svc)
    svc.speech_start(identity, svc.wall_ms())
    svc.speech_finish(identity, completed=False, playback_position_ms=position)
    assert log_rows(svc) == []
    records = [json.loads(line) for line in svc.log.path.with_name('timing.jsonl').read_text(encoding='utf-8').splitlines()]
    assert records[-1]['event'] == 'playback_finish'
    assert records[-1]['unconfirmed_reason'] in {'interrupted_position_unknown', 'no_confirmed_words'}


def test_interrupted_description_is_announce_until_recommendation_is_spoken(service, monkeypatch):
    svc, timer, _ = service
    identity = enqueue(svc, 'Район 1. Ставь 200 рублей.', action='recommend')
    monkeypatch.setattr(svc.synthesizer, 'spoken_prefix', lambda *args: 'Район 1.', raising=False)
    svc.speech_start(identity, svc.wall_ms())
    svc.speech_finish(identity, completed=False, playback_position_ms=500)
    row, = log_rows(svc)
    assert row['action'] == 'announce' and row['bid'] == ''


def test_missing_finish_does_not_invent_full_sentence_and_late_receipt_is_logged(service):
    svc, timer, _ = service
    identity = enqueue(svc)
    svc.speech_start(identity, svc.wall_ms())
    timer.seconds = 25
    svc.tick()
    assert svc.utterances[identity]['finish_ack_missing']
    assert log_rows(svc) == []
    svc.speech_finish(identity, completed=True, playback_position_ms=2100)
    assert log_rows(svc)[0]['real_ts'] == '2026-12-04 12:00:00.000'


def test_finish_before_start_can_be_retried_after_delayed_start(service):
    svc, timer, _ = service
    identity = enqueue(svc)
    with pytest.raises(RecordedShiftError):
        svc.speech_finish(identity, completed=True, playback_position_ms=2100)
    assert 'finish_receipt' not in svc.utterances[identity]
    svc.speech_start(identity, svc.wall_ms())
    assert svc.speech_finish(identity, completed=True, playback_position_ms=2100)['logged']
    assert len(log_rows(svc)) == 1


def test_full_multi_order_assistant_utterance_has_shared_text_and_start(service):
    svc, timer, _ = service
    timer.seconds = 5
    text = 'Заказ номер 001 и заказ номер 2 доступны.'
    identity = svc._enqueue(text, svc.runtime.snapshot(), orders=['001', '2'])['utterance_id']
    svc.speech_start(identity, svc.wall_ms())
    timer.seconds = 8
    svc.speech_finish(identity)
    rows = log_rows(svc)
    assert [row['order_id'] for row in rows] == ['001', '2']
    assert {row['text'] for row in rows} == {text}
    assert {row['real_ts'] for row in rows} == {'2026-12-04 12:00:05.000'}


def test_interrupted_multi_order_speech_does_not_log_unheard_later_reference(service, monkeypatch):
    svc, timer, _ = service
    timer.seconds = 5
    text = 'Заказ номер 001 доступен, заказ номер 2 тоже.'
    identity = svc._enqueue(text, svc.runtime.snapshot(), orders=['001', '2'])['utterance_id']
    monkeypatch.setattr(svc.synthesizer, 'spoken_prefix', lambda *args: 'Заказ номер 001 доступен', raising=False)
    svc.speech_start(identity, svc.wall_ms())
    svc.speech_finish(identity, completed=False, playback_position_ms=1200)
    row, = log_rows(svc)
    assert row['order_id'] == '001'


@pytest.mark.parametrize('bad', [-1, float('nan'), float('inf'), True, '100'])
def test_bad_playback_position_rejected_without_logging(service, bad):
    svc, timer, _ = service
    identity = enqueue(svc)
    svc.speech_start(identity, svc.wall_ms())
    with pytest.raises(RecordedShiftError):
        svc.speech_finish(identity, completed=False, playback_position_ms=bad)
    assert log_rows(svc) == []


def test_http_finish_passes_completion_and_position_to_transcript(folder, tmp_path):
    rt, timer = runtime(folder)
    synth = Speech(tmp_path/'speech.wav')
    synth.spoken_prefix = lambda path, text, position: 'Район 1,' if position == 800 else ''
    app = create_recorded_app(folder, runtime=rt, model=Model(), synthesizer=synth,
        recognizer_factory=Factory(), admin_key='operator', pairing_code='1234', warmup=False, output=tmp_path/'run')
    app.state.recorded.wall_ms = lambda: timer.wall().timestamp()*1000
    with TestClient(app) as client:
        token = client.post('/demo/connect', json={'pairing_code': '1234'}).json()['access_token']
        headers = {'Authorization': 'Bearer '+token}
        client.post('/recorded/admin/start', headers={'X-Admin-Key': 'operator'}).raise_for_status()
        # Feed is silent. Exercise the transcript HTTP contract with an explicit
        # queued answer, independent of automatic notification scheduling.
        identity = enqueue(app.state.recorded, text='Район 1, подача 800 метров.')
        client.post('/demo/recorded/speech-start', headers=headers, json={
            'utterance_id': identity, 'playback_epoch_ms': timer.wall().timestamp()*1000}).raise_for_status()
        empty = client.get('/recorded/admin/log', headers={'X-Admin-Key': 'operator'}).text
        assert len(empty.splitlines()) == 1
        response = client.post('/demo/recorded/speech-finish', headers=headers, json={
            'utterance_id': identity, 'completed': False, 'playback_position_ms': 800})
        response.raise_for_status()
        assert response.json()['logged']
        import csv, io
        row, = list(csv.DictReader(io.StringIO(client.get('/recorded/admin/log', headers={'X-Admin-Key': 'operator'}).text)))
        assert row['text'] == 'Район 1,' and row['bid'] == ''
