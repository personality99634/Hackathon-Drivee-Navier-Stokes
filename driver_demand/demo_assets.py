"""Locate distributable demo assets in a source checkout or release copy."""

from pathlib import Path


def default_apk_path(root: str | Path) -> Path:
    root = Path(root)
    built = root / "android/app/build/outputs/apk/debug/app-debug.apk"
    if built.is_file():
        return built
    return root / "downloads/driver-ai-demo.apk"
