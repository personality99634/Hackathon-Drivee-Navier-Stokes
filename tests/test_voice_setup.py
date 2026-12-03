"""Offline installer checks: no model libraries and no network calls."""

from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import zipfile

import pytest

from driver_demand.backend.voice_model_files import (
    DEFAULT_ENGINE, MODEL_SPECS, VOSK_ARCHIVE, ModelFile, ModelSpec,
    required_models, verified_model_files,
)
from scripts import setup_voice as setup


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_spec(data=b"model", *, urls=("https://models.test/pinned/model",)):
    return ModelFile("weights.onnx", sha(data), urls)


def offline(*args, **kwargs):
    raise AssertionError("Network must not be used")


def no_parts(folder):
    assert not list(folder.rglob("*.part"))


def test_pinned_manifest_contains_only_required_models_and_notices():
    assert DEFAULT_ENGINE == "hybrid"
    assert required_models("vosk") == ()
    assert [spec.folder for spec in required_models()] == ["silero-vad", "gigaam-v4-ctc-int8", "gigaam-v3-rnnt-int8"]
    assert required_models("gigaam-v3")[-1].folder == "gigaam-v3-rnnt-int8"
    assert [spec.folder for spec in required_models("gigaam-v4")] == ["silero-vad", "gigaam-v4-ctc-int8"]
    assert {item.name for item in MODEL_SPECS["gigaam-v4"].files if item.runtime} == {
        "model.int8.onnx", "tokens.txt",
    }
    for spec in MODEL_SPECS.values():
        assert spec.license == "MIT"
        assert any(item.name == "LICENSE" and not item.runtime for item in spec.files)
        assert all(len(item.sha256) == 64 and "/main/" not in item.urls[0] for item in spec.files)
        assert not any(item.name.endswith(".py") for item in spec.files)
    with pytest.raises(ValueError, match="Unknown voice engine"):
        required_models("unknown")


@pytest.mark.parametrize("filename", ["../escape", "/absolute", "a/../escape", r"a\escape", "X:/escape", "."])
def test_manifest_rejects_unsafe_paths(filename):
    with pytest.raises(ValueError, match="relative path"):
        ModelFile(filename, sha(b"x"), ("https://models.test/file",))


def test_manifest_rejects_missing_hash():
    with pytest.raises(ValueError, match="pinned SHA-256"):
        ModelFile("model", "", ("https://models.test/file",))


def test_matching_cache_never_opens_network_or_rewrites_file(tmp_path):
    item = file_spec()
    target = tmp_path / item.name
    target.write_bytes(b"model")
    original = target.stat().st_mtime_ns
    assert setup.download_file(item, tmp_path, opener=offline) == "verified-cache"
    assert target.stat().st_mtime_ns == original
    no_parts(tmp_path)


def test_download_replaces_bad_cache_only_after_verified_complete_body(tmp_path):
    item = file_spec()
    target = tmp_path / item.name
    target.write_bytes(b"old")

    class ObservedResponse(io.BytesIO):
        def read(self, size=-1):
            assert target.read_bytes() == b"old"
            return super().read(size)

    def opener(url, *, timeout):
        assert url == item.urls[0]
        assert timeout == 40
        return ObservedResponse(b"model")

    assert setup.download_file(item, tmp_path, opener=opener) == item.urls[0]
    assert target.read_bytes() == b"model"
    no_parts(tmp_path)


def test_hash_mismatch_never_publishes_bytes_or_loses_previous_file(tmp_path):
    item = file_spec()
    target = tmp_path / item.name
    target.write_bytes(b"previous")
    with pytest.raises(setup.DownloadError, match="SHA-256 mismatch"):
        setup.download_file(item, tmp_path, opener=lambda *a, **k: io.BytesIO(b"wrong"), attempts=1)
    assert target.read_bytes() == b"previous"
    no_parts(tmp_path)


def test_primary_failure_falls_back_to_pinned_mirror(tmp_path):
    item = file_spec(urls=("https://models.test/primary", "https://models.test/mirror"))
    calls = []

    def opener(url, **kwargs):
        calls.append(url)
        if url.endswith("primary"):
            raise TimeoutError("connection timed out")
        return io.BytesIO(b"model")

    assert setup.download_file(item, tmp_path, opener=opener, attempts=1) == item.urls[1]
    assert calls == list(item.urls)
    no_parts(tmp_path)


def test_transient_read_failure_retries_without_appending_old_bytes(tmp_path):
    item, calls, sleeps = file_spec(), [], []

    class BrokenResponse(io.BytesIO):
        def read(self, size=-1):
            if self.tell():
                raise ConnectionResetError("interrupted")
            return super().read(2)

    def opener(*args, **kwargs):
        calls.append(args)
        return BrokenResponse(b"model") if len(calls) == 1 else io.BytesIO(b"model")

    setup.download_file(item, tmp_path, opener=opener, sleep=sleeps.append)
    assert len(calls) == 2 and sleeps == [0.5]
    assert (tmp_path / item.name).read_bytes() == b"model"
    no_parts(tmp_path)


def test_deadline_rechecked_after_slow_read(tmp_path):
    now = [0.0]

    class SlowResponse(io.BytesIO):
        def read(self, size=-1):
            now[0] += 10
            return super().read(size)

    with pytest.raises(setup.DownloadError, match="time budget"):
        setup.download_file(file_spec(), tmp_path, opener=lambda *a, **k: SlowResponse(b"model"),
                            attempts=1, deadline=3, clock=lambda: now[0])
    assert not (tmp_path / "weights.onnx").exists()
    no_parts(tmp_path)


def test_oversized_download_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "MAX_FILE_BYTES", 2)
    with pytest.raises(setup.DownloadError, match="size limit"):
        setup.download_file(file_spec(), tmp_path, opener=lambda *a, **k: io.BytesIO(b"model"), attempts=1)
    no_parts(tmp_path)


def test_model_install_writes_sources_hashes_and_license_after_all_files(tmp_path):
    item = file_spec()
    license_file = ModelFile("LICENSE", sha(b"MIT"), ("https://models.test/license",), runtime=False)
    spec = ModelSpec("tiny-model", "Test/model", "abc123", "MIT", (item, license_file))
    bodies = {item.urls[0]: b"model", license_file.urls[0]: b"MIT"}
    folder = setup.install_model(spec, tmp_path, opener=lambda url, **k: io.BytesIO(bodies[url]))
    source = json.loads((folder / "SOURCE.json").read_text(encoding="utf-8"))
    assert source["license"] == "MIT" and source["revision"] == "abc123"
    assert source["files"] == {item.name: item.sha256, "LICENSE": license_file.sha256}
    assert source["sources"][item.name] == list(item.urls)
    assert verified_model_files(tmp_path, spec, include_notices=True)
    (folder / "LICENSE").unlink()
    assert verified_model_files(tmp_path, spec)
    assert not verified_model_files(tmp_path, spec, include_notices=True)
    (folder / item.name).write_bytes(b"corrupt")
    assert not verified_model_files(tmp_path, spec)


def zip_bytes(entries):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, body in entries:
            archive.writestr(name, body)
    return output.getvalue()


def valid_archive():
    return zip_bytes([(f"{setup.MODEL_NAME}/am/final.mdl", b"acoustics"),
                      (f"{setup.MODEL_NAME}/conf/model.conf", b"configuration")])


def test_local_archive_verified_and_extracted_without_network(tmp_path, monkeypatch):
    body = valid_archive()
    archive = tmp_path / "local.zip"
    archive.write_bytes(body)
    monkeypatch.setattr(setup, "VOSK_ARCHIVE", replace(VOSK_ARCHIVE, sha256=sha(body)))
    root = tmp_path / "models"
    model = setup.install_vosk(root, archive=archive, opener=offline)
    target = model / "am" / "final.mdl"
    assert target.read_bytes() == b"acoustics"
    source = json.loads((model / "SOURCE.json").read_text())
    assert source["archive_sha256"] == sha(body)
    assert source["files"]["am/final.mdl"] == sha(b"acoustics")
    assert source["download_source"] == "verified-local-archive"
    original = target.stat().st_mtime_ns
    setup.install_vosk(root, archive=archive, opener=offline)
    assert target.stat().st_mtime_ns == original
    no_parts(root)


def test_local_archive_hash_failure_never_uses_network(tmp_path):
    archive = tmp_path / "bad.zip"
    archive.write_bytes(valid_archive())
    with pytest.raises(ValueError, match="Local archive.*SHA-256"):
        setup.install_vosk(tmp_path / "models", archive=archive, opener=offline)
    assert not (tmp_path / "models" / setup.MODEL_NAME).exists()


def test_mirror_flag_reverses_only_vosk_source_order(tmp_path, monkeypatch):
    body, calls = valid_archive(), []
    monkeypatch.setattr(setup, "VOSK_ARCHIVE", replace(VOSK_ARCHIVE, sha256=sha(body)))

    def opener(url, **kwargs):
        calls.append(url)
        return io.BytesIO(body)

    setup.install_vosk(tmp_path, mirror=True, opener=opener)
    assert calls == [VOSK_ARCHIVE.urls[1]]


@pytest.mark.parametrize("bad_name", [f"{setup.MODEL_NAME}/../../escape", "other/model", f"{setup.MODEL_NAME}/X:/escape"])
def test_archive_rejects_every_unsafe_entry_before_extracting(tmp_path, bad_name):
    archive = tmp_path / "unsafe.zip"
    archive.write_bytes(zip_bytes([(f"{setup.MODEL_NAME}/am/final.mdl", b"ok"), (bad_name, b"bad")]))
    with pytest.raises(ValueError, match="Unexpected archive entry"):
        setup.extract_vosk(archive, tmp_path / "models")
    assert not (tmp_path / "models").exists()


def test_install_selects_only_requested_engine(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(setup, "install_vosk", lambda folder, **kwargs: called.append("vosk"))
    monkeypatch.setattr(setup, "install_model", lambda spec, folder, **kwargs: called.append(spec.folder))
    setup.install(folder=tmp_path)
    assert called == ["vosk", "silero-vad", "gigaam-v4-ctc-int8", "gigaam-v3-rnnt-int8"]
    called.clear()
    setup.install("vosk", folder=tmp_path)
    assert called == ["vosk"]
    called.clear()
    setup.install("gigaam-v4", folder=tmp_path)
    assert called == ["vosk", "silero-vad", "gigaam-v4-ctc-int8"]
    called.clear()
    setup.install("gigaam-v3", folder=tmp_path)
    assert called == ["vosk", "silero-vad", "gigaam-v3-rnnt-int8"]


def test_cli_preserves_archive_mirror_and_defaults_to_hybrid(monkeypatch):
    calls = []
    monkeypatch.setattr(setup, "install", lambda *a, **k: calls.append((a, k)))
    setup.main([])
    assert calls[-1] == (("hybrid",), {"archive": None, "mirror": False})
    setup.main(["--engine=hybrid"])
    assert calls[-1] == (("hybrid",), {"archive": None, "mirror": False})
    setup.main(["--engine=vosk", "--archive", "local.zip", "--mirror"])
    assert calls[-1] == (("vosk",), {"archive": Path("local.zip"), "mirror": True})
