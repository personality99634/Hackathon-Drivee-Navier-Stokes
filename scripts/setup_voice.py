"""Install pinned local speech models; no training or runtime downloading.

Default hybrid: Vosk preview + Silero VAD + GigaAM-v4 CTC INT8 for ordinary
questions + GigaAM-v3 RNN-T INT8 for smart replies. Use --engine=vosk for the
small legacy installation, or --engine=gigaam-v3 / --engine=gigaam-v4 for a
single final model. --archive and --mirror still select the Vosk ZIP source;
all downloaded files must match the pinned SHA-256 manifest.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import http.client
import json
from pathlib import Path, PurePosixPath
import stat
import sys
import time
import urllib.request
import uuid
import zipfile


# Direct execution works before the project has been installed with pip.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from driver_demand.backend.voice_model_files import (  # noqa: E402
    DEFAULT_ENGINE, ENGINES, MODEL_ROOT, VOSK_ARCHIVE, VOSK_NAME,
    VOSK_PRIMARY, VOSK_MIRROR, VOSK_SHA256, ModelFile, file_digest, required_models,
)

# Preserve these names for callers of the earlier Vosk-only installer.
MODEL_NAME, SHA256, PRIMARY, MIRROR = VOSK_NAME, VOSK_SHA256, VOSK_PRIMARY, VOSK_MIRROR
digest = file_digest
MAX_FILE_BYTES = 512 * 1024 * 1024


class DownloadError(RuntimeError):
    pass


def _partial_for(path):
    return path.with_name(f".{path.name}.{uuid.uuid4().hex}.part")


def download_file(item: ModelFile, folder, *, opener=None, attempts=2,
                  timeout=40, deadline=900, clock=time.monotonic, sleep=time.sleep):
    """Verify cache or download to a temporary file before atomic replacement."""
    if attempts < 1:
        raise ValueError("At least one download attempt is required")
    target = Path(folder) / item.name
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and digest(target) == item.sha256:
        print(f"Verified cache: {target.name}", flush=True)
        return "verified-cache"
    opener = opener or urllib.request.urlopen
    errors = []
    for attempt in range(attempts):
        for url in item.urls:
            partial = _partial_for(target)
            try:
                print(f"Downloading {item.name} (attempt {attempt + 1})", flush=True)
                started = clock()
                total, checksum = 0, hashlib.sha256()
                with opener(url, timeout=timeout) as response, partial.open("wb") as output:
                    while True:
                        if clock() - started > deadline:
                            raise TimeoutError("Download exceeded its time budget")
                        chunk = response.read(1024 * 1024)
                        if clock() - started > deadline:
                            raise TimeoutError("Download exceeded its time budget")
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_FILE_BYTES:
                            raise ValueError("Downloaded model file exceeds the size limit")
                        output.write(chunk)
                        checksum.update(chunk)
                if checksum.hexdigest() != item.sha256:
                    raise ValueError(f"SHA-256 mismatch: {item.name}")
                partial.replace(target)
                return url
            except (OSError, ValueError, http.client.HTTPException) as exc:
                errors.append(f"{url}: {exc}")
                print(f"Download failed: {exc}", flush=True)
            finally:
                partial.unlink(missing_ok=True)
        if attempt + 1 < attempts:
            sleep(min(2.0, 0.5 * (2 ** attempt)))
    raise DownloadError(f"Could not download {item.name}: " + "; ".join(errors))


def write_source(folder, metadata):
    target = Path(folder) / "SOURCE.json"
    partial = _partial_for(target)
    try:
        partial.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)


def install_model(spec, folder, **download_options):
    model = Path(folder) / spec.folder
    sources = {item.name: download_file(item, model, **download_options) for item in spec.files}
    write_source(model, {
        "model": spec.model, "revision": spec.revision, "license": spec.license,
        "files": {item.name: item.sha256 for item in spec.files},
        "sources": {item.name: list(item.urls) for item in spec.files},
        "download_sources": sources,
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "training": "pretrained; unchanged",
    })
    print(f"Verified model ready: {model}", flush=True)
    return model


def extract_vosk(archive, folder):
    """Extract only the verified model tree; publish each checked file atomically."""
    folder = Path(folder)
    hashes = {}
    with zipfile.ZipFile(archive) as zipped:
        entries = zipped.infolist()
        # Check the whole archive before writing anything, including symlinks.
        for entry in entries:
            path = PurePosixPath(entry.filename)
            if (not path.parts or path.parts[0] != MODEL_NAME or path.is_absolute()
                    or ".." in path.parts or "\\" in entry.filename or ":" in entry.filename
                    or stat.S_ISLNK(entry.external_attr >> 16)):
                raise ValueError("Unexpected archive entry")
        if zipped.testzip() is not None:
            raise ValueError("Archive CRC verification failed")
        if not any(item.filename == f"{MODEL_NAME}/am/final.mdl" for item in entries):
            raise ValueError("Archive does not contain the expected acoustic model")
        for entry in entries:
            if entry.is_dir():
                continue
            relative = PurePosixPath(entry.filename)
            target = folder.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = _partial_for(target)
            checksum = hashlib.sha256()
            try:
                with zipped.open(entry) as source, partial.open("wb") as output:
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        checksum.update(chunk)
                        output.write(chunk)
                expected = checksum.hexdigest()
                if not target.is_file() or digest(target) != expected:
                    partial.replace(target)
                hashes[str(PurePosixPath(*relative.parts[1:]))] = expected
            finally:
                partial.unlink(missing_ok=True)
    return hashes


def install_vosk(folder, *, archive=None, mirror=False, **download_options):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    item = replace(VOSK_ARCHIVE, urls=tuple(reversed(VOSK_ARCHIVE.urls))) if mirror else VOSK_ARCHIVE
    if archive is not None:
        archive = Path(archive)
        if not archive.is_file() or digest(archive) != item.sha256:
            raise ValueError("Local archive does not match the expected SHA-256")
        source = "verified-local-archive"
    else:
        source = download_file(item, folder, **download_options)
        archive = folder / item.name
    if digest(archive) != item.sha256:
        raise ValueError("Archive SHA-256 mismatch")
    hashes = extract_vosk(archive, folder)
    model = folder / MODEL_NAME
    write_source(model, {
        "model": MODEL_NAME, "license": "Apache-2.0", "primary_source": PRIMARY,
        "download_source": source, "archive_sha256": item.sha256, "files": hashes,
        "verified_at": datetime.now(timezone.utc).isoformat(), "training": "pretrained; unchanged",
    })
    print(f"Verified model ready: {model}", flush=True)
    return model


def install(engine=DEFAULT_ENGINE, *, folder=MODEL_ROOT, archive=None, mirror=False, **download_options):
    models = required_models(engine)  # Reject unknown engine before any writes.
    installed = [install_vosk(folder, archive=archive, mirror=mirror, **download_options)]
    installed.extend(install_model(spec, folder, **download_options) for spec in models)
    return installed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=ENGINES, default=DEFAULT_ENGINE)
    parser.add_argument("--archive", type=Path, help="Use an existing Vosk ZIP; SHA-256 is still verified")
    parser.add_argument("--mirror", action="store_true", help="Try the pinned Vosk mirror first")
    args = parser.parse_args(argv)
    try:
        install(args.engine, archive=args.archive, mirror=args.mirror)
    except (OSError, ValueError, zipfile.BadZipFile, DownloadError) as exc:
        raise SystemExit(f"Voice setup failed: {exc}") from exc


if __name__ == "__main__":
    main()
