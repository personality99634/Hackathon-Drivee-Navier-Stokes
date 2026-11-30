"""Download and verify the publisher's frozen quantized sentence model.

Run from the project: .venv\Scripts\python.exe scripts\setup_semantic_model.py
Only pinned data artifacts are downloaded; no publisher Python code is executed.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from driver_demand.backend.embedding import (  # noqa: E402
    DEFAULT_MODEL_PATH,
    MAX_TOKENS,
    MODEL_DIMENSION,
    MODEL_FILES,
    MODEL_ID,
    MODEL_REVISION,
    file_sha256,
    verify_model_file,
)


def download_file(destination: Path, spec: dict):
    if verify_model_file(destination, spec):
        print(f"Verified existing {destination.name}", flush=True)
        return
    url = f"https://huggingface.co/{MODEL_ID}/resolve/{MODEL_REVISION}/{spec['source']}"
    temporary = destination.with_name(destination.name + ".download")
    for attempt in range(3):
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": "Drive-demo-model-setup/1.0"}
            )
            print(
                f"Downloading {spec['source']} ({spec['size'] / 1_000_000:.1f} MB)",
                flush=True,
            )
            with urllib.request.urlopen(
                request, timeout=45
            ) as response, temporary.open("wb") as output:
                count = 0
                last_progress = time.monotonic()
                while chunk := response.read(1024 * 1024):
                    output.write(chunk)
                    count += len(chunk)
                    if count > spec["size"]:
                        raise ValueError("Downloaded file exceeds the pinned size")
                    if time.monotonic() - last_progress >= 15:
                        print(
                            f"  {count / 1_000_000:.1f}/{spec['size'] / 1_000_000:.1f} MB",
                            flush=True,
                        )
                        last_progress = time.monotonic()
            if not verify_model_file(temporary, spec):
                raise ValueError(f"Checksum or size mismatch: {destination.name}")
            temporary.replace(destination)
            return
        except Exception:
            temporary.unlink(missing_ok=True)
            if attempt == 2:
                raise
            print("Download failed; retrying pinned artifact", flush=True)
            time.sleep(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_MODEL_PATH)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    for filename, spec in MODEL_FILES.items():
        download_file(args.output / filename, spec)
    manifest = {
        "model_id": MODEL_ID,
        "revision": MODEL_REVISION,
        "source": f"https://huggingface.co/{MODEL_ID}/tree/{MODEL_REVISION}",
        "license": "Apache-2.0",
        "dimension": MODEL_DIMENSION,
        "max_tokens": MAX_TOKENS,
        "pooling": "attention_mask_mean_then_l2",
        "runtime": "onnxruntime CPUExecutionProvider",
        "training_performed": False,
        "files": {
            name: {**spec, "local_sha256": file_sha256(args.output / name)}
            for name, spec in MODEL_FILES.items()
        },
    }
    (args.output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Model ready: {args.output.resolve()}", flush=True)


if __name__ == "__main__":
    main()
