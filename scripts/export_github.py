"""Export a clean repository without local state; safely update managed files."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ".publication-manifest.json"
DIRECTORIES = (
    "driver_demand",
    "android",
    "scripts",
    "tests",
    "examples",
    "docs",
    ".github",
    "datasets",
    "downloads",
)
ROOT_FILES = (
    "README.md",
    "pyproject.toml",
    "requirements.lock",
    ".gitignore",
    ".gitattributes",
    ".editorconfig",
    "THIRD_PARTY_NOTICES.md",
    "Server Panel.cmd",
    "Public Access.cmd",
    "Stop Public Access.cmd",
)
MODEL_FILES = ("city.pt", "pricing.pt", "city_metrics.json", "pricing_metrics.json")
EXCLUDED_DIRS = {
    "__pycache__",
    ".pytest_cache",
    ".gradle",
    ".git",
    ".venv",
    ".tools",
    "build",
}
EXCLUDED_SUFFIXES = {".pyc", ".pyo", ".keystore", ".jks", ".log", ".sqlite3", ".db"}


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def safe_path(root, name):
    relative = PurePosixPath(name)
    if relative.is_absolute() or ".." in relative.parts or "\\" in name or ":" in name:
        raise ValueError(f"Unsafe relative path: {name}")
    path = root.joinpath(*relative.parts)
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Path leaves the destination: {name}")
    cursor = path
    while cursor != root:
        if cursor.is_symlink():
            raise ValueError(f"Symbolic links are not managed: {name}")
        cursor = cursor.parent
    return path


def source_files(source):
    result = {}
    for name in ROOT_FILES:
        path = source / name
        if path.is_file():
            result[name] = path
    for directory in DIRECTORIES:
        folder = source / directory
        if not folder.is_dir():
            continue
        for path in folder.rglob("*"):
            relative = path.relative_to(source)
            if any(
                part in EXCLUDED_DIRS or part.endswith(".egg-info")
                for part in relative.parts
            ):
                continue
            if path.is_symlink():
                raise ValueError(f"Source symbolic links are not exported: {relative}")
            if (
                not path.is_file()
                or path.suffix.lower() in EXCLUDED_SUFFIXES
                or path.name == "local.properties"
            ):
                continue
            result[relative.as_posix()] = path
    for filename in MODEL_FILES:
        path = source / "artifacts/city-v1" / filename
        if path.is_file():
            result[path.relative_to(source).as_posix()] = path
    for checkpoint in ('historical', 'production'):
        for filename in ('model.pt', 'manifest.json', 'metrics.json'):
            path = source / 'artifacts/profitability-v1' / checkpoint / filename
            if path.is_file():
                result[path.relative_to(source).as_posix()] = path
    for path in (source / 'artifacts/recorded-priors').glob('before-*.json'):
        if path.is_file():
            result[path.relative_to(source).as_posix()] = path
    built_apk = source / "android/app/build/outputs/apk/debug/app-debug.apk"
    if built_apk.is_file():
        result["downloads/driver-ai-demo.apk"] = built_apk
    return dict(sorted(result.items()))


def export(source, destination, *, dry_run=False):
    source = Path(source).resolve()
    destination = Path(destination).absolute()
    if (
        destination.is_symlink()
        or destination.resolve() == source
        or source.is_relative_to(destination.resolve())
    ):
        raise ValueError(
            "The destination must be a separate project directory, not the source or its parent."
        )
    destination = destination.resolve()
    previous_path = destination / MANIFEST
    previous = {}
    if previous_path.exists():
        previous_doc = json.loads(previous_path.read_text(encoding="utf-8"))
        if previous_doc.get("version") != 1:
            raise ValueError("Unsupported publication manifest")
        previous = previous_doc["files"]
    selected = source_files(source)
    current = {name: digest(path) for name, path in selected.items()}
    updates, removals, conflicts = [], [], []
    for name, checksum in current.items():
        target = safe_path(destination, name)
        if target.exists():
            if not target.is_file():
                conflicts.append(name)
                continue
            actual = digest(target)
            if actual == checksum:
                continue
            if previous.get(name) != actual:
                conflicts.append(name)
                continue
        updates.append(name)
    for name, checksum in previous.items():
        if name in current:
            continue
        target = safe_path(destination, name)
        if target.exists():
            if not target.is_file() or digest(target) != checksum:
                conflicts.append(name)
            else:
                removals.append(name)
    if conflicts:
        raise ValueError(
            "Destination has independent changes; nothing was copied: "
            + ", ".join(conflicts)
        )
    report = {
        "files": len(current),
        "bytes": sum(p.stat().st_size for p in selected.values()),
        "updated": updates,
        "removed": removals,
        "dry_run": dry_run,
    }
    if dry_run:
        return report
    destination.mkdir(parents=True, exist_ok=True)
    for name in updates:
        target = safe_path(destination, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".publication-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            with selected[name].open("rb") as original:
                shutil.copyfileobj(original, stream, 1024 * 1024)
        try:
            if digest(temporary) != current[name]:
                raise RuntimeError(
                    f"Source changed during export: {name}; retry the export"
                )
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    # Only previously managed, unchanged individual files can be removed.
    # Never mirror-delete directories or touch .git, databases, keys or environments.
    for name in removals:
        safe_path(destination, name).unlink()
    payload = (
        json.dumps({"version": 1, "files": current}, ensure_ascii=False, indent=2)
        + "\n"
    )
    temporary_manifest = destination / (MANIFEST + ".tmp")
    temporary_manifest.write_text(payload, encoding="utf-8")
    temporary_manifest.replace(previous_path)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        print(
            json.dumps(
                export(args.source, args.destination, dry_run=args.dry_run),
                ensure_ascii=False,
                indent=2,
            )
        )
    except (ValueError, OSError, KeyError, json.JSONDecodeError) as error:
        parser.exit(1, f"Export failed: {error}\n")


if __name__ == "__main__":
    main()
