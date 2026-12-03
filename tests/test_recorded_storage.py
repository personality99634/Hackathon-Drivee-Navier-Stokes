"""Input CSV folders are read-only even with custom artifact locations."""
import hashlib
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from driver_demand.backend.recorded_shift import RecordedShift, RecordedShiftError
from driver_demand.backend.recorded_storage import recorded_output
from driver_demand import recorded_server
from scripts import check_recorded_runtime, evaluate_recorded, extract_recorded_shift
from test_recorded_assistant import Model, Speech, Factory
from test_recorded_shift import folder, runtime


def fingerprint(folder):
    return {str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in folder.rglob('*') if path.is_file()}


@pytest.mark.parametrize('relative', ['.', 'logs', 'sub/../cache'])
def test_app_rejects_output_inside_csv_before_model_or_cache_initialization(folder, relative, monkeypatch):
    before = fingerprint(folder)
    model, speech = Mock(), Mock()
    monkeypatch.setattr(recorded_server, 'select_model', model)
    monkeypatch.setattr(recorded_server, 'RecordedSpeechSynthesizer', speech)
    with pytest.raises(RecordedShiftError, match='входных CSV'):
        recorded_server.create_recorded_app(folder, output=folder/relative)
    model.assert_not_called()
    speech.assert_not_called()
    assert fingerprint(folder) == before


def test_output_parent_does_not_allow_audio_cache_to_coincide_with_input(tmp_path):
    with pytest.raises(RecordedShiftError, match='Кеш озвучки'):
        recorded_output(tmp_path/'audio-cache', tmp_path)
    assert recorded_output(tmp_path/'final_shift', tmp_path/'results') == tmp_path/'results'


@pytest.mark.parametrize('option,target', [('--output', 'generated'), ('--admin-key-file', 'admin.key')])
def test_cli_rejects_derived_input_paths_before_binding_socket_or_writing_key(folder, tmp_path, monkeypatch, option, target):
    before = fingerprint(folder)
    socket = Mock()
    monkeypatch.setattr(recorded_server.socket, 'socket', socket)
    args = ['--folder', str(folder), '--output', str(tmp_path/'results'), '--admin-key-file', str(tmp_path/'admin.key'),
            option, str(folder/target)]
    with pytest.raises(SystemExit) as error:
        recorded_server.main(args)
    assert error.value.code == 2
    socket.assert_not_called()
    assert fingerprint(folder) == before and not (tmp_path/'admin.key').exists()


def test_custom_output_keeps_all_runtime_artifacts_outside_input(folder, tmp_path):
    before = fingerprint(folder)
    rt, timer = runtime(folder)
    output = tmp_path/'results'
    app = recorded_server.create_recorded_app(folder, runtime=rt, output=output, model=Model(),
        synthesizer=Speech(tmp_path/'voice.wav'), recognizer_factory=Factory(), admin_key='operator', warmup=False)
    with TestClient(app) as client:
        pair = client.post('/demo/connect', json={'pairing_code': 'drivee'}).json()
        headers = {'Authorization': 'Bearer '+pair['access_token'], 'X-Trip-Trace': 'read-only-input'}
        client.post('/recorded/admin/start', headers={'X-Admin-Key': 'operator'}).raise_for_status()
        client.post('/demo/orders/001/accept', headers=headers, json={'run_id': rt.run_id}).raise_for_status()
        assert app.state.recorded.log.path == output/rt.run_id/'log.csv'
        assert (output/rt.run_id/'log.csv').is_file()
        assert (output/rt.run_id/'trip-logs.sqlite3').is_file()
    assert fingerprint(folder) == before
    assert {path.suffix for path in folder.iterdir()} == {'.csv'}


def test_legacy_manifest_can_still_be_read_without_modification(folder):
    (folder/'manifest.json').write_text('{"kind":"development_example_not_final_shift"}', encoding='utf-8')
    before = fingerprint(folder)
    assert RecordedShift.from_folder(folder).metadata['shift_id'] == 'shift-01'
    assert fingerprint(folder) == before


def test_extraction_rejects_manifest_inside_either_csv_folder_before_writes(folder, tmp_path):
    before = fingerprint(folder)
    output = tmp_path/'extracted'
    for path in (folder/'manifest.json', output/'manifest.json'):
        with pytest.raises(RecordedShiftError, match='входных CSV'):
            extract_recorded_shift.extract(folder, output, manifest_path=path)
    assert fingerprint(folder) == before and not output.exists()


def test_diagnostic_scripts_cannot_write_reports_into_recording(folder, monkeypatch):
    before = fingerprint(folder)
    evaluate = Mock()
    monkeypatch.setattr(evaluate_recorded, 'evaluate', evaluate)
    with pytest.raises(RecordedShiftError, match='входных CSV'):
        evaluate_recorded.main(['--recording', str(folder), '--log', 'unused.csv', '--output', str(folder/'report.json')])
    with pytest.raises(RecordedShiftError, match='входных CSV'):
        check_recorded_runtime.main(['--folder', str(folder), '--output', str(folder/'check')])
    evaluate.assert_not_called()
    assert fingerprint(folder) == before
