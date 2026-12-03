"""A reserved next trip suppresses presentation, never the source recording."""
from concurrent.futures import Future
import hashlib

import pytest
from fastapi.testclient import TestClient

from driver_demand.backend.recorded_assistant import RecordedAssistant
from driver_demand.backend.ui_commands import UiCommandRouter
from driver_demand.recorded_server import create_recorded_app
from test_recorded_assistant import Model, Speech, Factory, log_rows
from test_recorded_shift import folder, runtime, write, rows, at


def queue_recording(folder):
    write(folder, 'smart_notifications', [
        ['shift-01', '007', '2', at(5), '1', 350, 220, 1],
        ['shift-01', '007', '3', at(6), '1', 450, 350, 1],
        ['shift-01', '007', '4', at(8), '1', 550, 750, 1],
    ])
    orders = rows(folder, 'orders')
    next(row for row in orders if row[0] == '4')[1] = at(7)
    write(folder, 'orders', orders)


class ControlledSpeech(Speech):
    def __init__(self, path, ready):
        super().__init__(path)
        self.ready_now, self.futures = ready, []

    def submit(self, text):
        self.texts.append(text)
        value = Future()
        if self.ready_now:
            value.set_result(self.path)
        self.futures.append(value)
        return value


@pytest.mark.parametrize('audio_ready', [False, True])
@pytest.mark.parametrize('complete_at', [9, 41])
def test_api_reservation_blocks_pending_and_new_smart_audio_until_promotion(
        folder, tmp_path, audio_ready, complete_at):
    queue_recording(folder)
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob('*.csv')}
    rt, timer = runtime(folder)
    synth = ControlledSpeech(tmp_path/'speech.wav', audio_ready)
    app = create_recorded_app(folder, runtime=rt, model=Model(), synthesizer=synth,
        recognizer_factory=Factory(), admin_key='operator', pairing_code='1234',
        warmup=False, output=tmp_path/'output')
    svc = app.state.recorded
    svc.wall_ms = lambda: timer.wall().timestamp()*1000
    with TestClient(app) as client:
        token = client.post('/demo/connect', json={'pairing_code': '1234'}).json()['access_token']
        auth = {'Authorization': 'Bearer '+token}
        client.post('/recorded/admin/start', headers={'X-Admin-Key': 'operator'}).raise_for_status()
        client.post('/demo/orders/001/accept', headers=auth, json={'run_id': rt.run_id}).raise_for_status()
        timer.seconds = 6
        svc.tick()
        initial = client.get('/demo/recorded/utterances', headers=auth).json()
        voice = next(v for v in initial['utterances'] if v['source'] == 'notification')
        assert voice['order_id'] == initial['smart_offer']['order']['order_id'] == '2'
        assert voice['audio_ready'] == audio_ready
        source = rt.snapshot()
        chosen = next(n for n in source['notifications'] if n['order_id'] == '3')
        result = client.post('/demo/orders/3/accept', headers=auth,
            json={'run_id': rt.run_id, 'notification_id': chosen['id']})
        result.raise_for_status()
        assert result.json()['status'] == 'queued'
        assert rt.snapshot() == source

        # Revalidate immediately, without relying on the periodic worker tick.
        assert client.get('/demo/smart-offer', headers=auth).json()['offer'] is None
        pending = client.get('/demo/recorded/utterances', headers=auth).json()
        assert pending['smart_offer'] is None and pending['utterances'] == []
        assert not client.post('/demo/recorded/speech-ready', headers=auth,
                               json={'utterance_id': voice['utterance_id']}).json()['allowed']
        assert client.get('/demo/recorded/audio/'+voice['utterance_id'], headers=auth).status_code == 409
        if not audio_ready:
            svc.utterances[voice['utterance_id']]['future'].set_result(synth.path)
        svc.tick()
        assert svc.utterances[voice['utterance_id']]['cancelled']

        timer.seconds = 8
        original = rt.snapshot()
        submitted = len(synth.texts)
        svc.tick()
        raw = client.get('/demo/recorded/notifications', headers=auth).json()['notifications']
        assert [n['order_id'] for n in raw] == ['2', '3', '4']
        assert svc.poll()['utterances'] == [] and svc.smart_offer() is None
        assert len(synth.texts) == submitted and rt.snapshot() == original

        timer.seconds = complete_at
        before = rt.snapshot()
        promoted = client.post('/demo/orders/001/complete', headers=auth, json={'run_id': rt.run_id})
        promoted.raise_for_status()
        assert promoted.json()['trip_snapshot']['order']['order_id'] == '3'
        assert promoted.json()['queued_order'] is None
        svc.tick()
        resumed = client.get('/demo/recorded/utterances', headers=auth).json()
        if complete_at == 9:
            offer = resumed['smart_offer']
            assert offer['order']['order_id'] == '2'
            assert offer['remaining_seconds'] == 26 and offer['expires_at'] == at(35)
            assert offer['utterance_id'] != voice['utterance_id']
            assert [v['order_id'] for v in resumed['utterances']] == ['2']
        else:
            assert resumed['smart_offer'] is None and resumed['utterances'] == []
            assert len(synth.texts) == submitted  # Nothing expired is replayed after promotion.
        assert rt.snapshot() == before and log_rows(svc) == []
        assert rt.actions()[-1]['ts'] == before['simulated_at']
    assert hashes == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.glob('*.csv')}


def test_reservation_keeps_started_audio_and_explicit_replies_but_not_auto_reply_context(folder, tmp_path):
    queue_recording(folder)
    rt, timer = runtime(folder)
    svc = RecordedAssistant(rt, Model(), Speech(tmp_path/'speech.wav'), tmp_path/'log',
        router=UiCommandRouter(), wall_ms=lambda: timer.wall().timestamp()*1000)
    svc.start()
    svc.perform('accept', '001', run_id=rt.run_id, event_id='first')
    timer.seconds = 6
    svc.tick()
    voice = svc.poll()['utterances'][0]
    svc.speech_start(voice['utterance_id'], svc.wall_ms())
    notice = next(n for n in rt.snapshot()['notifications'] if n['order_id'] == '3')
    svc.perform('accept', '3', run_id=rt.run_id, event_id='next', notification_id=notice['id'])
    svc.tick()
    playing = svc.utterances[voice['utterance_id']]
    assert playing['started'] and not playing['finished'] and not playing['cancelled']
    assert svc.smart_offer() is None and svc.poll()['utterances'] == []
    from driver_demand.backend.recorded_shift import RecordedShiftError
    with pytest.raises(RecordedShiftError):
        svc.reply_context('007', voice['utterance_id'])
    svc.speech_finish(voice['utterance_id'])
    reply = svc.command({'source': 'button', 'text': 'В каком мы районе?', 'event_id': 'zone',
                         'context': {'run_id': rt.run_id}})
    assert svc.speech_ready(reply['utterance_id'])['allowed']
    assert [v['source'] for v in svc.poll()['utterances']] == ['reply']
    assert svc.trips.snapshot()['queued_order']['order_id'] == '3'
    assert len(log_rows(svc)) == 1  # Only the actually started narration was logged.
