"""Corpus/provenance checks without SAPI, ASR libraries or model weights."""

import hashlib
import json

import numpy as np
import pytest

from scripts import benchmark_voice as benchmark


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    monkeypatch.setattr(benchmark, "ROOT", tmp_path)
    monkeypatch.setattr(benchmark, "SMART", [("accept", "бери", "accept", None)])
    monkeypatch.setattr(benchmark, "FREE", [])
    monkeypatch.setattr(benchmark, "BACKGROUND", ["background"])

    def fake_synthesize(text, path):
        benchmark.write_wav(path, np.full(1600, .1, dtype=np.float32))

    monkeypatch.setattr(benchmark, "synthesize", fake_synthesize)
    return tmp_path / "corpus"


@pytest.mark.parametrize("engine", ["hybrid", "gigaam-typo"])
def test_cli_rejects_unsupported_engine_before_creating_corpus_or_model(tmp_path, monkeypatch, engine):
    def forbidden(*args, **kwargs):
        pytest.fail("Invalid engine must be rejected before synthesis or model loading")

    monkeypatch.setattr(benchmark, "build_corpus", forbidden)
    monkeypatch.setattr(benchmark, "CommandTranscriber", forbidden)
    with pytest.raises(SystemExit) as error:
        benchmark.main(["--folder", str(tmp_path / "out"), "--engines", engine])
    assert error.value.code == 2
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("bad", [np.array([], dtype=np.float32), np.zeros(100, dtype=np.float32),
                                 np.array([np.nan], dtype=np.float32), np.array([np.inf], dtype=np.float32)])
@pytest.mark.parametrize("source", ["clean", "noise"])
def test_invalid_clean_or_noise_never_gets_snr_labels(corpus, monkeypatch, bad, source):
    noise_path = corpus.parent / "room.wav"
    noise_path.write_bytes(b"stub-source")

    def fake_samples(path):
        is_noise = path == noise_path
        return bad if is_noise == (source == "noise") else np.full(1600, .1, dtype=np.float32)

    monkeypatch.setattr(benchmark, "samples", fake_samples)
    with pytest.raises(ValueError, match="nonempty|finite|silent"):
        benchmark.build_corpus(corpus, noise_path)
    assert not (corpus / "manifest.json").exists()
    assert not list(corpus.glob("*_5db.wav"))
    assert not list(corpus.glob("*_10db.wav"))


def test_silent_active_noise_overlap_is_rejected_even_when_recording_has_sound(corpus, monkeypatch):
    noise_path = corpus.parent / "room.wav"
    noise_path.write_bytes(b"stub-source")

    def fake_samples(path):
        if path == noise_path:
            noise = np.zeros(20000, dtype=np.float32)
            noise[-1] = .2  # Sound exists, but not during the chosen command.
            return noise
        return np.full(1600, .1, dtype=np.float32)

    monkeypatch.setattr(benchmark, "samples", fake_samples)
    with pytest.raises(ValueError, match="Noise overlap.*silent"):
        benchmark.build_corpus(corpus, noise_path)
    assert not (corpus / "manifest.json").exists()
    assert not list(corpus.glob("*_5db.wav"))


def test_supplied_noise_hash_tracks_exact_source_file_and_noisy_cases(corpus):
    noise_path = corpus.parent / "room.wav"
    noise = (.15 * np.sin(np.arange(16000, dtype=np.float32) * .17)).astype(np.float32)
    benchmark.write_wav(noise_path, noise)
    manifest = benchmark.build_corpus(corpus, noise_path)
    assert manifest["noise_source_sha256"] == hashlib.sha256(noise_path.read_bytes()).hexdigest()
    assert manifest["noise_source_format"] == "source WAV file"
    cases = {case["snr_db"]: case for case in manifest["cases"] if case["id"].startswith("smart_accept")}
    assert set(cases) == {None, 5, 10}
    assert len({case["sha256"] for case in cases.values()}) == 3
    for case in manifest["cases"]:
        assert case["sha256"] == hashlib.sha256((corpus / case["wav"]).read_bytes()).hexdigest()


def test_synthetic_noise_hash_is_normalized_pcm_and_repeatable(corpus):
    first = benchmark.build_corpus(corpus)
    expected_background = np.full(16000 * 20, .5, dtype=np.float32)
    assert first["noise_source_sha256"] == hashlib.sha256(benchmark.pcm(expected_background)).hexdigest()
    assert first["noise_source_format"] == "normalized synthetic PCM16 LE mono 16000 Hz"
    second = benchmark.build_corpus(corpus)
    assert second == first


def test_report_preserves_source_hash_and_requested_decoder(corpus, monkeypatch):
    loaded = []

    class FakeModel:
        def __init__(self, engine):
            self.engine = engine

        def load(self):
            loaded.append(self.engine)

        def transcribe(self, audio):
            assert audio and len(audio) % 2 == 0
            return "бери"

    monkeypatch.setattr(benchmark, "CommandTranscriber", FakeModel)
    benchmark.main(["--folder", str(corpus), "--engines", "gigaam-v4"])
    manifest = json.loads((corpus / "manifest.json").read_text(encoding="utf-8"))
    report = json.loads((corpus / "report.json").read_text(encoding="utf-8"))
    assert loaded == ["gigaam-v4"]
    assert set(report["summary"]) == {"gigaam-v4"}
    assert report["noise_source_sha256"] == manifest["noise_source_sha256"]
    assert report["noise_source_format"] == manifest["noise_source_format"]
    assert all(result["engine"] == "gigaam-v4" for result in report["results"])
