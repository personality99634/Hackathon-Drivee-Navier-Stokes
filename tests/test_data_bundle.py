import hashlib
import importlib.util
import json
from pathlib import Path
import random

import pytest


MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "data_bundle.py"
SPEC = importlib.util.spec_from_file_location("data_bundle", MODULE_PATH)
data_bundle = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(data_bundle)


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    randomizer = random.Random(41)
    for index, name in enumerate(data_bundle.FULL_FILES):
        # CRLF, UTF-8 BOM and Cyrillic must survive without CSV reserialization.
        body = "\ufeffid,comment\r\n1,Якутск\r\n".encode("utf-8")
        body += randomizer.randbytes(2500 + index * 10)
        (root / name).write_bytes(body)
    return root


def test_roundtrip_multiple_parts_and_deterministic_reuse(source, tmp_path):
    bundle, restored = tmp_path / "bundle", tmp_path / "restored"
    manifest = data_bundle.pack_bundle(source, bundle, max_part_bytes=127)
    assert len(manifest["files"]) == 5
    assert all(len(entry["parts"]) > 1 for entry in manifest["files"])
    assert all(
        part["size"] <= 127 for entry in manifest["files"] for part in entry["parts"]
    )
    assert data_bundle.verify_bundle(bundle) == manifest
    assert data_bundle.unpack_bundle(bundle, restored) == manifest
    for name in data_bundle.CORE_FILES:
        assert (source / name).read_bytes() == (restored / name).read_bytes()
    timestamps = {p.name: p.stat().st_mtime_ns for p in bundle.glob("*.part*")}
    assert data_bundle.pack_bundle(source, bundle, max_part_bytes=127) == manifest
    assert timestamps == {p.name: p.stat().st_mtime_ns for p in bundle.glob("*.part*")}
    assert (
        data_bundle.pack_bundle(source, tmp_path / "independent", max_part_bytes=127)
        == manifest
    )
    restored_time = (restored / "orders.csv").stat().st_mtime_ns
    data_bundle.unpack_bundle(bundle, restored)
    assert (restored / "orders.csv").stat().st_mtime_ns == restored_time


def test_corrupt_part_does_not_publish_csv(source, tmp_path):
    bundle = tmp_path / "bundle"
    manifest = data_bundle.pack_bundle(source, bundle, max_part_bytes=127)
    bad_part = bundle / manifest["files"][-1]["parts"][1]["filename"]
    damaged = bytearray(bad_part.read_bytes())
    damaged[30] ^= 0xFF
    bad_part.write_bytes(damaged)
    with pytest.raises(data_bundle.BundleError, match="checksum mismatch"):
        data_bundle.verify_bundle(bundle)
    with pytest.raises(data_bundle.BundleError, match="checksum mismatch"):
        data_bundle.unpack_bundle(bundle, tmp_path / "restored")
    assert not list((tmp_path / "restored").glob("*.csv"))


@pytest.mark.parametrize(
    "name",
    [
        "../outside.csv",
        "..\\outside.csv",
        "/outside.csv",
        "C:outside.csv",
        "orders.csv:stream",
    ],
)
def test_manifest_path_traversal_rejected(source, tmp_path, name):
    bundle = tmp_path / "bundle"
    manifest = data_bundle.pack_bundle(source, bundle)
    manifest["files"][0]["parts"][0]["filename"] = name
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(data_bundle.BundleError, match="filenames"):
        data_bundle.unpack_bundle(bundle, tmp_path / "restored")
    assert not (tmp_path / "outside.csv").exists()


def test_different_existing_csv_is_never_overwritten(source, tmp_path):
    bundle, restored = tmp_path / "bundle", tmp_path / "restored"
    data_bundle.pack_bundle(source, bundle)
    restored.mkdir()
    (restored / "zone_demand.csv").write_bytes(b"locally changed\r\n")
    with pytest.raises(data_bundle.BundleError, match="Refusing to overwrite"):
        data_bundle.unpack_bundle(bundle, restored)
    assert (restored / "zone_demand.csv").read_bytes() == b"locally changed\r\n"
    assert len(list(restored.iterdir())) == 1


def test_full_bundle_source_change_and_original_checksum(source, tmp_path):
    bundle = tmp_path / "bundle"
    data_bundle.pack_bundle(source, bundle)
    (source / "orders.csv").write_bytes(b"small\r\n")
    manifest = data_bundle.pack_bundle(source, bundle, full=True)
    assert len(manifest["files"]) == 7
    assert manifest["files"][0]["sha256"] == hashlib.sha256(b"small\r\n").hexdigest()
    assert data_bundle.verify_bundle(bundle) == manifest
    manifest["files"][0]["sha256"] = "0" * 64
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(data_bundle.BundleError, match="CSV checksum mismatch"):
        data_bundle.verify_bundle(bundle)


def test_symlink_parts_and_output_rejected(source, tmp_path):
    bundle = tmp_path / "bundle"
    manifest = data_bundle.pack_bundle(source, bundle)
    link = tmp_path / "link-test"
    try:
        link.symlink_to(source, target_is_directory=True)
    except OSError:
        pytest.skip("Creating symbolic links is not permitted on this machine")
    with pytest.raises(data_bundle.BundleError, match="links"):
        data_bundle.unpack_bundle(bundle, link)
    part = bundle / manifest["files"][0]["parts"][0]["filename"]
    saved = tmp_path / "saved-part"
    part.rename(saved)
    part.symlink_to(saved)
    with pytest.raises(data_bundle.BundleError, match="links"):
        data_bundle.verify_bundle(bundle)
