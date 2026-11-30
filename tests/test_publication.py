import json

import pytest

from scripts.export_github import export


def test_export_preserves_local_state_and_detects_independent_edits(tmp_path):
    source, target = tmp_path / "source", tmp_path / "review copy"
    (source / "driver_demand").mkdir(parents=True)
    (source / "README.md").write_text("First\n", encoding="utf-8")
    (source / "driver_demand/api.py").write_text("version = 1\n", encoding="utf-8")
    (source / ".tools").mkdir()
    (source / ".tools/private.json").write_text("secret", encoding="utf-8")
    export(source, target)
    assert not (target / ".tools").exists()
    (target / ".git").mkdir()
    (target / ".git/config").write_text("keep", encoding="utf-8")
    (target / "README.md").write_text("Independent edit\n", encoding="utf-8")
    (source / "README.md").write_text("Second\n", encoding="utf-8")
    (source / "driver_demand/api.py").write_text("version = 2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="independent changes"):
        export(source, target)
    assert (target / "driver_demand/api.py").read_text() == "version = 1\n"
    assert (target / ".git/config").read_text() == "keep"


def test_update_removes_only_unchanged_managed_files_and_dry_run_does_not_write(
    tmp_path,
):
    source, target = tmp_path / "source", tmp_path / "review copy"
    (source / "driver_demand").mkdir(parents=True)
    (source / "driver_demand/old.py").write_text("old", encoding="utf-8")
    export(source, target, dry_run=True)
    assert not target.exists()
    export(source, target)
    (target / "notes.txt").write_text("private note", encoding="utf-8")
    (source / "driver_demand/old.py").unlink()
    export(source, target)
    assert not (target / "driver_demand/old.py").exists()
    assert (target / "notes.txt").read_text() == "private note"


def test_manifest_cannot_delete_outside_destination(tmp_path):
    source, target = tmp_path / "source", tmp_path / "review copy"
    source.mkdir()
    target.mkdir()
    victim = tmp_path / "private.txt"
    victim.write_text("keep", encoding="utf-8")
    (target / ".publication-manifest.json").write_text(
        json.dumps({"version": 1, "files": {"../private.txt": "anything"}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unsafe"):
        export(source, target)
    assert victim.read_text() == "keep"
