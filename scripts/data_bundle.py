"""Pack and restore the city CSV archive using only the Python standard library.

Each CSV is a deterministic gzip stream split into Git-friendly parts. The
manifest records the checksums of both the source bytes and compressed parts.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from typing import BinaryIO
import zlib


MAX_PART_BYTES = 20 * 1024 * 1024
CHUNK_BYTES = 1024 * 1024
CORE_FILES = (
    "orders.csv",
    "bids.csv",
    "shifts.csv",
    "zone_demand.csv",
    "zone_distances.csv",
)
FULL_FILES = CORE_FILES + ("feed_snapshots.csv", "smart_notifications.csv")


class BundleError(ValueError):
    """An archive is unsafe, incomplete, corrupt, or conflicts with local data."""


def _check_not_link(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise BundleError(f"Symbolic links and reparse points are not allowed: {path}")


def _directory(path: str | Path, *, create: bool = False) -> Path:
    root = Path(os.path.abspath(os.fspath(path)))
    for item in reversed((root, *root.parents)):
        _check_not_link(item)
    if create:
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise BundleError(f"Directory does not exist: {root}")
    return root


def _regular_file(path: Path) -> None:
    _check_not_link(path)
    if not path.is_file():
        raise BundleError(f"Regular file does not exist: {path}")


def _sha256(path: Path) -> tuple[int, str]:
    _regular_file(path)
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _plain_name(value: object) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", value)
        or value in (".", "..")
    ):
        raise BundleError("Manifest filenames must be plain relative filenames")
    return value


def _size_and_hash(entry: dict, *, allow_empty: bool) -> None:
    size = entry.get("size")
    if type(size) is not int or size < (0 if allow_empty else 1):
        raise BundleError("Invalid byte size in manifest")
    if not isinstance(entry.get("sha256"), str) or not re.fullmatch(
        r"[0-9a-f]{64}", entry["sha256"]
    ):
        raise BundleError("Invalid SHA-256 in manifest")


def _load_manifest(bundle: Path) -> dict:
    path = bundle / "manifest.json"
    _regular_file(path)
    if path.stat().st_size > 4 * 1024 * 1024:
        raise BundleError("Manifest is too large")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise BundleError(f"Cannot read manifest: {exc}") from exc
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("version")) is not int
        or manifest["version"] != 1
    ):
        raise BundleError("Unsupported manifest version")
    if manifest.get("compression") != "gzip":
        raise BundleError("Unsupported compression")
    entries = manifest.get("files")
    if not isinstance(entries, list) or not 1 <= len(entries) <= len(FULL_FILES):
        raise BundleError("Invalid file list")
    used: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise BundleError("Invalid file entry")
        name = _plain_name(entry.get("filename"))
        if name not in FULL_FILES or name in used:
            raise BundleError("Unknown or duplicate CSV filename")
        used.add(name)
        _size_and_hash(entry, allow_empty=True)
        parts = entry.get("parts")
        if not isinstance(parts, list) or not parts:
            raise BundleError("Every CSV must have compressed parts")
        for number, part in enumerate(parts, 1):
            if not isinstance(part, dict):
                raise BundleError("Invalid part entry")
            part_name = _plain_name(part.get("filename"))
            if part_name != f"{name}.gz.part{number:03d}" or part_name in used:
                raise BundleError("Invalid or duplicate part filename")
            used.add(part_name)
            _size_and_hash(part, allow_empty=False)
            if part["size"] > MAX_PART_BYTES:
                raise BundleError("Compressed part exceeds the 20 MiB limit")
    return manifest


class _PartWriter:
    def __init__(self, directory: Path, filename: str, limit: int):
        self.directory = directory
        self.filename = filename
        self.limit = limit
        self.parts: list[dict] = []
        self.stream: BinaryIO | None = None
        self.size = 0
        self.digest = hashlib.sha256()
        self.part_name = ""

    def _finish_part(self) -> None:
        if self.stream is not None:
            self.stream.close()
            self.parts.append(
                {
                    "filename": self.part_name,
                    "size": self.size,
                    "sha256": self.digest.hexdigest(),
                }
            )
            self.stream = None

    def write(self, data: bytes) -> int:
        remaining = memoryview(data)
        total = len(remaining)
        while remaining:
            if self.stream is None:
                self.part_name = f"{self.filename}.gz.part{len(self.parts) + 1:03d}"
                self.stream = (self.directory / self.part_name).open("xb")
                self.size = 0
                self.digest = hashlib.sha256()
            piece = remaining[: self.limit - self.size]
            self.stream.write(piece)
            self.digest.update(piece)
            self.size += len(piece)
            remaining = remaining[len(piece) :]
            if self.size == self.limit:
                self._finish_part()
        return total

    def flush(self) -> None:
        if self.stream is not None:
            self.stream.flush()

    def close(self) -> None:
        self._finish_part()


class _PartReader(io.RawIOBase):
    def __init__(self, bundle: Path, parts: list[dict]):
        super().__init__()
        self.paths = iter(bundle / part["filename"] for part in parts)
        self.stream: BinaryIO | None = None

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        while True:
            if self.stream is None:
                path = next(self.paths, None)
                if path is None:
                    return 0
                _regular_file(path)
                self.stream = path.open("rb")
            count = self.stream.readinto(buffer)
            if count:
                return count
            self.stream.close()
            self.stream = None

    def close(self) -> None:
        if self.stream is not None:
            self.stream.close()
        super().close()


def _verify_parts(bundle: Path, entry: dict) -> None:
    for part in entry["parts"]:
        actual = _sha256(bundle / part["filename"])
        if actual != (part["size"], part["sha256"]):
            raise BundleError(f"Compressed part checksum mismatch: {part['filename']}")


def _restore_entry(
    bundle: Path, entry: dict, destination: BinaryIO | None = None
) -> None:
    """Verify compressed and original bytes, optionally writing the latter."""
    _verify_parts(bundle, entry)
    digest = hashlib.sha256()
    size = 0
    try:
        with _PartReader(bundle, entry["parts"]) as raw:
            with io.BufferedReader(raw, CHUNK_BYTES) as joined:
                with gzip.GzipFile(fileobj=joined, mode="rb") as stream:
                    while chunk := stream.read(CHUNK_BYTES):
                        size += len(chunk)
                        if size > entry["size"]:
                            raise BundleError(
                                f"Expanded CSV exceeds declared size: {entry['filename']}"
                            )
                        digest.update(chunk)
                        if destination is not None:
                            destination.write(chunk)
    except (EOFError, OSError, zlib.error) as exc:
        raise BundleError(
            f"Invalid gzip stream for {entry['filename']}: {exc}"
        ) from exc
    if (size, digest.hexdigest()) != (entry["size"], entry["sha256"]):
        raise BundleError(f"CSV checksum mismatch: {entry['filename']}")


def pack_bundle(
    source: str | Path,
    output: str | Path,
    full: bool = False,
    max_part_bytes: int = MAX_PART_BYTES,
) -> dict:
    """Create a bundle without changing sources; reuse verified unchanged files."""
    if type(max_part_bytes) is not int or not 1 <= max_part_bytes <= MAX_PART_BYTES:
        raise ValueError("max_part_bytes must be between 1 byte and 20 MiB")
    source_root = _directory(source)
    names = FULL_FILES if full else CORE_FILES
    sources = {name: _sha256(source_root / name) for name in names}
    bundle = _directory(output, create=True)
    old_manifest = (
        _load_manifest(bundle) if (bundle / "manifest.json").exists() else None
    )
    old_entries = (
        {entry["filename"]: entry for entry in old_manifest["files"]}
        if old_manifest
        else {}
    )
    manifest = {"version": 1, "compression": "gzip", "files": []}
    with tempfile.TemporaryDirectory(prefix=".packing-", dir=bundle) as temporary:
        staging = Path(temporary)
        new_parts: list[str] = []
        for name in names:
            size, checksum = sources[name]
            previous = old_entries.get(name)
            if previous and (previous["size"], previous["sha256"]) == (size, checksum):
                _restore_entry(bundle, previous)
                manifest["files"].append(previous)
                continue
            writer = _PartWriter(staging, name, max_part_bytes)
            observed_size = 0
            observed_hash = hashlib.sha256()
            try:
                with gzip.GzipFile(
                    filename="", mode="wb", fileobj=writer, compresslevel=6, mtime=0
                ) as compressed:
                    with (source_root / name).open("rb") as stream:
                        while chunk := stream.read(CHUNK_BYTES):
                            observed_size += len(chunk)
                            observed_hash.update(chunk)
                            compressed.write(chunk)
            finally:
                writer.close()
            if (observed_size, observed_hash.hexdigest()) != (size, checksum):
                raise BundleError(f"Source changed while packing: {name}")
            manifest["files"].append(
                {
                    "filename": name,
                    "size": size,
                    "sha256": checksum,
                    "parts": writer.parts,
                }
            )
            new_parts.extend(part["filename"] for part in writer.parts)
        for name in new_parts:
            _check_not_link(bundle / name)
            if (bundle / name).exists() and not (bundle / name).is_file():
                raise BundleError(f"Part path is not a regular file: {name}")
        _check_not_link(bundle / "manifest.json")
        manifest_path = staging / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        for name in new_parts:
            os.replace(staging / name, bundle / name)
        os.replace(manifest_path, bundle / "manifest.json")
        # Remove only obsolete parts previously tracked by this manifest.
        kept = {
            part["filename"] for entry in manifest["files"] for part in entry["parts"]
        }
        for entry in old_entries.values():
            for part in entry["parts"]:
                path = bundle / part["filename"]
                if part["filename"] not in kept:
                    _check_not_link(path)
                    path.unlink(missing_ok=True)
    return manifest


def verify_bundle(bundle: str | Path) -> dict:
    """Verify the manifest, compressed parts, and reconstructed CSV checksums."""
    root = _directory(bundle)
    manifest = _load_manifest(root)
    for entry in manifest["files"]:
        _restore_entry(root, entry)
    return manifest


def unpack_bundle(bundle: str | Path, output: str | Path) -> dict:
    """Restore exact original bytes without replacing different existing CSVs."""
    root = _directory(bundle)
    manifest = _load_manifest(root)
    destination = _directory(output, create=True)
    skip: set[str] = set()
    # Detect every existing-file conflict before writing any CSV.
    for entry in manifest["files"]:
        target = destination / entry["filename"]
        _check_not_link(target)
        if target.exists():
            if _sha256(target) != (entry["size"], entry["sha256"]):
                raise BundleError(
                    f"Refusing to overwrite different existing CSV: {entry['filename']}"
                )
            skip.add(entry["filename"])
    with tempfile.TemporaryDirectory(
        prefix=".unpacking-", dir=destination
    ) as temporary:
        staging = Path(temporary)
        for entry in manifest["files"]:
            if entry["filename"] in skip:
                _restore_entry(root, entry)
                continue
            with (staging / entry["filename"]).open("xb") as stream:
                _restore_entry(root, entry, stream)
        for entry in manifest["files"]:
            name = entry["filename"]
            if name not in skip:
                target = destination / name
                _check_not_link(target)
                # Exclusive creation also prevents overwriting a concurrently created file.
                with target.open("xb") as stream:
                    try:
                        with (staging / name).open("rb") as restored:
                            shutil.copyfileobj(restored, stream, CHUNK_BYTES)
                    except BaseException:
                        stream.close()
                        target.unlink(missing_ok=True)
                        raise
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("pack", help="Create or update a compressed CSV bundle")
    pack.add_argument(
        "--source",
        required=True,
        type=Path,
        help="Directory containing the original CSV files",
    )
    pack.add_argument(
        "--output",
        required=True,
        type=Path,
        help="Directory for the manifest and compressed parts",
    )
    pack.add_argument(
        "--full",
        action="store_true",
        help="Include feed snapshots and smart notifications (all seven files)",
    )
    unpack = commands.add_parser(
        "unpack", help="Restore and verify the original CSV bytes"
    )
    unpack.add_argument("--bundle", required=True, type=Path)
    unpack.add_argument("--output", required=True, type=Path)
    verify = commands.add_parser(
        "verify", help="Verify parts and original CSV checksums without extracting"
    )
    verify.add_argument("--bundle", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.command == "pack":
            manifest = pack_bundle(args.source, args.output, args.full)
        elif args.command == "unpack":
            manifest = unpack_bundle(args.bundle, args.output)
        else:
            manifest = verify_bundle(args.bundle)
    except (BundleError, OSError, ValueError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    print(
        json.dumps(
            {
                "operation": args.command,
                "files": len(manifest["files"]),
                "source_bytes": sum(entry["size"] for entry in manifest["files"]),
                "compressed_bytes": sum(
                    part["size"]
                    for entry in manifest["files"]
                    for part in entry["parts"]
                ),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
