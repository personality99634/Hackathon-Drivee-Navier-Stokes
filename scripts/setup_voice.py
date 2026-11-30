"""Download the frozen, pretrained Russian Vosk model; no training occurs.

Run with the project's Python: .venv/Scripts/python.exe scripts/setup_voice.py
The primary archive is tried first, then an identical SHA-256-pinned mirror.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
import urllib.request
import zipfile


MODEL_NAME = "vosk-model-small-ru-0.22"
SHA256 = "961d5ff98a17f4aa6de69864d0aa71fa5bac682301d2b5d17a3f24c5c99a46d4"
PRIMARY = f"https://alphacephei.com/vosk/models/{MODEL_NAME}.zip"
MIRROR = (
    "https://huggingface.co/localstack/vosk-models/resolve/"
    f"134b459c770227b318e258e933bca437c107b198/{MODEL_NAME}.zip?download=true"
)


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--archive",
        type=Path,
        help="Use an already downloaded ZIP (SHA-256 is still verified)",
    )
    parser.add_argument(
        "--mirror", action="store_true", help="Try the pinned mirror first"
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    folder = root / "artifacts" / "voice"
    folder.mkdir(parents=True, exist_ok=True)
    archive = args.archive or folder / (MODEL_NAME + ".zip")
    source_url = "verified-local-archive"
    if not archive.exists() or digest(archive) != SHA256:
        if args.archive:
            raise SystemExit("Local archive does not match the expected SHA-256")
        sources = [MIRROR, PRIMARY] if args.mirror else [PRIMARY, MIRROR]
        errors = []
        for url in sources:
            partial = archive.with_suffix(".zip.part")
            print(f"Downloading {url}", flush=True)
            try:
                started = time.monotonic()
                with urllib.request.urlopen(url, timeout=20) as response, partial.open(
                    "wb"
                ) as output:
                    while True:
                        chunk = response.read(256 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
                        if time.monotonic() - started > 600:
                            raise TimeoutError("Download exceeded 10 minutes")
                if digest(partial) != SHA256:
                    raise ValueError("Downloaded archive SHA-256 mismatch")
                partial.replace(archive)
                source_url = url
                break
            except Exception as exc:
                partial.unlink(missing_ok=True)
                errors.append(str(exc))
                print(f"Download failed: {exc}", flush=True)
        else:
            raise SystemExit("Could not download the voice model: " + "; ".join(errors))

    if digest(archive) != SHA256:
        raise SystemExit("Archive SHA-256 mismatch")
    with zipfile.ZipFile(archive) as zipped:
        for entry in zipped.infolist():
            target = (folder / entry.filename).resolve()
            if (
                not target.is_relative_to(folder.resolve())
                or entry.filename.split("/")[0] != MODEL_NAME
            ):
                raise SystemExit("Unexpected archive entry")
        if zipped.testzip() is not None:
            raise SystemExit("Archive CRC verification failed")
        zipped.extractall(folder)
    model = folder / MODEL_NAME
    if not (model / "am" / "final.mdl").is_file():
        raise SystemExit("Archive does not contain the expected acoustic model")
    (model / "SOURCE.json").write_text(
        json.dumps(
            {
                "model": MODEL_NAME,
                "license": "Apache-2.0",
                "primary_source": PRIMARY,
                "download_source": source_url,
                "archive_sha256": SHA256,
                "downloaded_at": datetime.now(timezone.utc).isoformat(),
                "training": "pretrained; unchanged",
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Verified model ready: {model}", flush=True)


if __name__ == "__main__":
    main()
