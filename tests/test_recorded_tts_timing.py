"""Interrupted speech is a measured prefix, never a duration-scaled transcript."""
import hashlib
import json
import wave

import pytest

from driver_demand.backend.recorded_tts import RecordedSpeechSynthesizer


def wav(path, duration=4000):
    with wave.open(str(path), 'wb') as stream:
        stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        stream.writeframes(b'\x00\x00' * (16 * duration))


def word(start, count, position):
    return {'character_position': start, 'character_count': count,
            'audio_position_ms': position}


def sidecar(path, text, words):
    wav(path)
    value = {'version': 1, 'source': 'System.Speech.SpeakProgress',
             'text_sha256': hashlib.sha256(text.encode()).hexdigest(),
             'audio_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
             'duration_ms': 4000, 'words': words}
    path.with_suffix('.timing.json').write_text(json.dumps(value), encoding='utf-8')
    return value


@pytest.fixture
def synth(tmp_path):
    value = RecordedSpeechSynthesizer(tmp_path)
    yield value
    value.close()


def test_real_boundaries_only_and_numeric_expansion(synth, tmp_path):
    text = 'Район 48, 250 рублей. Бери.'
    path = tmp_path / 'answer.wav'
    sidecar(path, text, [word(0, 5, 100), word(6, 2, 500), word(6, 2, 800),
                         word(10, 3, 1200), word(10, 3, 1500), word(14, 6, 2000), word(22, 4, 2800)])
    expected = [(0, ''), (499, ''), (500, 'Район'), (800, 'Район'),
                (1199, 'Район'), (1200, 'Район 48'), (1500, 'Район 48'),
                (2000, 'Район 48, 250'), (2799, 'Район 48, 250'),
                (2800, 'Район 48, 250 рублей'), (40000, 'Район 48, 250 рублей')]
    for position, prefix in expected:
        assert synth.spoken_prefix(path, text, position) == prefix


def test_single_word_needs_explicit_completion(synth, tmp_path):
    path = tmp_path / 'single.wav'
    sidecar(path, 'Взял.', [word(0, 4, 100)])
    assert synth.spoken_prefix(path, 'Взял.', 9000) == ''


@pytest.mark.parametrize('position', [None, True, False, -1, float('nan'), float('inf'), '900'])
def test_unknown_or_invalid_position_never_claims_speech(synth, tmp_path, position):
    path = tmp_path / 'answer.wav'
    sidecar(path, 'Район 48', [word(0, 5, 100), word(6, 2, 500)])
    assert synth.spoken_prefix(path, 'Район 48', position) == ''


def test_utf16_offsets_are_converted_without_splitting_surrogates(synth, tmp_path):
    text, path = '🚕 Район 48', tmp_path / 'emoji.wav'
    sidecar(path, text, [word(3, 5, 100), word(9, 2, 500)])
    assert synth.spoken_prefix(path, text, 500) == '🚕 Район'


@pytest.mark.parametrize('damage', ['missing', 'invalid_json', 'wrong_text', 'wrong_audio', 'backwards',
                                    'overlap', 'outside_text', 'outside_audio', 'empty', 'surrogate'])
def test_untrusted_or_missing_timing_has_no_guessed_fallback(synth, tmp_path, damage):
    text, path = 'Район 48', tmp_path / 'answer.wav'
    value = sidecar(path, text, [word(0, 5, 100), word(6, 2, 500)])
    metadata = path.with_suffix('.timing.json')
    if damage == 'missing':
        metadata.unlink()
    elif damage == 'invalid_json':
        metadata.write_text('{')
    elif damage == 'wrong_audio':
        path.write_bytes(path.read_bytes() + b'changed')
    elif damage == 'wrong_text':
        text = 'Район 49'
    else:
        variants = {'backwards': [word(0, 5, 500), word(6, 2, 100)],
                    'overlap': [word(0, 5, 100), word(2, 2, 500)],
                    'outside_text': [word(6, 5, 100)], 'outside_audio': [word(0, 5, 5000)],
                    'empty': [], 'surrogate': [word(1, 1, 100)]}
        if damage == 'surrogate':
            text = '🚕 Район 48'
            value['text_sha256'] = hashlib.sha256(text.encode()).hexdigest()
        value['words'] = variants[damage]
        metadata.write_text(json.dumps(value), encoding='utf-8')
    assert synth.spoken_prefix(path, text, 9999) == ''


def test_old_wav_without_word_timing_is_resynthesized_and_new_cache_is_reused(synth, tmp_path):
    text = 'Район 48'
    digest = hashlib.sha256(text.encode()).hexdigest()
    destination = tmp_path / (digest + '.wav')
    wav(destination)
    rendered = []

    class Process:
        stdin = None

        def write(self, line):
            request = json.loads(line)
            rendered.append(request)
            wav(request['path'])
            synth.lines.put({'id': request['id'], 'ok': True,
                             'words': [word(0, 5, 100), word(6, 2, 500)]})

        def flush(self):
            pass

        def poll(self):
            return 0

    process = Process()
    process.stdin = process
    synth.process = process
    synth._open = lambda: None
    assert synth._render(text) == destination
    assert len(rendered) == 1
    assert synth._render(text) == destination
    assert len(rendered) == 1
    assert synth.spoken_prefix(destination, text, 500) == 'Район'
