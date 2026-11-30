"""Install the pinned official Windows x64 Cloudflare Tunnel binary.

Downloads and verifies the executable only; no server or tunnel is started.
Run with the project's Python: .venv/Scripts/python.exe scripts/setup_cloudflared.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import urllib.request


VERSION = "2026.11.2"
URL = f"https://github.com/cloudflare/cloudflared/releases/download/{VERSION}/cloudflared-windows-amd64.exe"
SHA256 = "555b46c85582461d189cac30d14ad05480d612613801be9f110b8ce08c5b2113"
SIZE = 55_470_800
DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / ".tools" / "cloudflared"


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def verified(path: Path) -> bool:
    return path.is_file() and path.stat().st_size == SIZE and digest(path) == SHA256


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=DEFAULT_OUTPUT, help="Installation directory"
    )
    args = parser.parse_args()
    binary = args.output / "cloudflared.exe"
    if verified(binary):
        print(f"Verified cloudflared {VERSION}: {binary.resolve()}")
        return

    args.output.mkdir(parents=True, exist_ok=True)
    partial = binary.with_suffix(".exe.download")
    request = urllib.request.Request(
        URL, headers={"User-Agent": "Drive-demo-tools-setup/1.0"}
    )
    print(
        f"Downloading cloudflared {VERSION} from the official release ({SIZE / 1_000_000:.1f} MB)",
        flush=True,
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response, partial.open(
            "wb"
        ) as output:
            count = 0
            while block := response.read(1024 * 1024):
                count += len(block)
                if count > SIZE:
                    raise RuntimeError("Downloaded executable exceeds the pinned size")
                output.write(block)
        if not verified(partial):
            raise RuntimeError(
                "cloudflared size or SHA-256 mismatch; executable was not installed"
            )
        partial.replace(binary)
    finally:
        partial.unlink(missing_ok=True)
    (args.output / "release.json").write_text(
        json.dumps({"version": VERSION, "download": URL, "sha256": SHA256}, indent=2)
        + "\n",
        encoding="utf-8",
    )
    print(f"Verified cloudflared {VERSION}: {binary.resolve()}")
    print("Installation complete. No server or tunnel was started.")


if __name__ == "__main__":
    main()
