"""Install pinned, portable Windows Android build tools inside this repository."""

from __future__ import annotations

import concurrent.futures
import hashlib
from pathlib import Path
import shutil
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / ".tools"
DOWNLOADS = TOOLS / "downloads"
# Google repository2-1.xml and Microsoft's published checksum, checked 2026-11-29.
PACKAGES = [
    (
        "jdk17.zip",
        "https://aka.ms/download-jdk/microsoft-jdk-17.0.21.1-1-windows-x64.zip",
        "sha256",
        "364901796b376c427b4a0ff1caebc7ed37c0b055d6a1846b2e2258fc3b166683",
        "jdk17",
        "bin/javac.exe",
    ),
    (
        "platform-35.zip",
        "https://dl.google.com/android/repository/platform-35_r02.zip",
        "sha1",
        "0bb560a90a7a2cbd0dd8348224d518b638fe7949",
        "android-sdk/platforms/android-35",
        "android.jar",
    ),
    (
        "build-tools35.zip",
        "https://dl.google.com/android/repository/build-tools_r35_windows.zip",
        "sha1",
        "af059bb67cf7786f45ee0db85e2d24985df1b4b6",
        "android-sdk/build-tools/35.0.0",
        "aapt2.exe",
    ),
    (
        "platform-tools.zip",
        "https://dl.google.com/android/repository/platform-tools_r37.0.3-win.zip",
        "sha1",
        "7fea85bc18d0480bc81d3603952d666f49496e5a",
        "android-sdk/platform-tools",
        "adb.exe",
    ),
]


def digest(path, algorithm):
    value = hashlib.new(algorithm)
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def install(package):
    name, url, algorithm, checksum, destination, marker = package
    target = TOOLS / destination
    marker_paths = (
        list(target.glob("*/bin/javac.exe"))
        if destination == "jdk17"
        else [target / marker]
    )
    if marker_paths and all(p.exists() for p in marker_paths):
        print(f"Already installed: {destination}", flush=True)
        return
    archive = DOWNLOADS / name
    if not archive.exists() or digest(archive, algorithm) != checksum:
        partial = archive.with_suffix(".partial")
        print(f"Downloading {name} from official distributor", flush=True)
        subprocess.run(
            [
                "curl.exe",
                "-fL",
                "--retry",
                "2",
                "--connect-timeout",
                "30",
                "-o",
                str(partial),
                url,
            ],
            check=True,
        )
        if digest(partial, algorithm) != checksum:
            raise RuntimeError(
                f"Checksum mismatch: {name}. Do not execute this archive."
            )
        partial.replace(archive)
    stage = TOOLS / "extract" / name.removesuffix(".zip")
    if stage.resolve().parent != (TOOLS / "extract").resolve():
        raise RuntimeError("Unexpected extraction directory")
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    with zipfile.ZipFile(archive) as z:
        z.extractall(stage)
    children = [p for p in stage.iterdir() if p.is_dir()]
    root = next((p for p in children if (p / marker).exists()), None)
    if root is None:
        raise RuntimeError(f"Unexpected archive layout: {name}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if destination == "jdk17":
        target.mkdir(exist_ok=True)
        shutil.move(str(root), str(target / root.name))
    else:
        if target.exists():
            raise RuntimeError(
                f"Incomplete SDK directory already exists: {target}. Inspect it before replacing."
            )
        shutil.move(str(root), str(target))
    print(f"Installed: {destination}", flush=True)


if __name__ == "__main__":
    DOWNLOADS.mkdir(parents=True, exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(install, PACKAGES))
    print("Ready. Run android/build.ps1. No global Java/Android settings were changed.")
