"""Pinned installation manifest for local speech models; never downloads files."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path, PurePosixPath
import re


MODEL_ROOT = Path(__file__).resolve().parents[2] / "artifacts" / "voice"
DEFAULT_ENGINE = "hybrid"
VOSK_NAME = "vosk-model-small-ru-0.22"
VOSK_SHA256 = "961d5ff98a17f4aa6de69864d0aa71fa5bac682301d2b5d17a3f24c5c99a46d4"
VOSK_PRIMARY = f"https://alphacephei.com/vosk/models/{VOSK_NAME}.zip"
VOSK_MIRROR = (
    "https://huggingface.co/localstack/vosk-models/resolve/"
    f"134b459c770227b318e258e933bca437c107b198/{VOSK_NAME}.zip?download=true"
)
V4_REVISION = "d39e2a200f596315acef7003d246b65a73e9a327"
V3_REVISION = "322c3b29492673eb7d0b434bfa9dfb8653e34d02"
SILERO_REVISION = "be95df9152c0d7618fa1edfeb296fc3dae32376f"
V4_BASE = f"https://huggingface.co/ai-babai/gigaam-v4-onnx/resolve/{V4_REVISION}"
V3_BASE = f"https://huggingface.co/istupakov/gigaam-v3-onnx/resolve/{V3_REVISION}"
SILERO_BASE = f"https://raw.githubusercontent.com/snakers4/silero-vad/{SILERO_REVISION}"
GIGAAM_LICENSE = (
    "https://raw.githubusercontent.com/salute-developers/GigaAM/"
    "e9bbf2e773eedd217c6f0d3b89b9728c41332b7d/LICENSE"
)


@dataclass(frozen=True)
class ModelFile:
    name: str
    sha256: str
    urls: tuple[str, ...]
    runtime: bool = True

    def __post_init__(self):
        path = PurePosixPath(self.name)
        if not path.parts or path.is_absolute() or ".." in path.parts or "\\" in self.name or ":" in self.name:
            raise ValueError("Model filename must be a safe relative path")
        if not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("Every model file requires a pinned SHA-256")
        if not self.urls or any(not url.startswith("https://") for url in self.urls):
            raise ValueError("Model files require fixed HTTPS sources")


@dataclass(frozen=True)
class ModelSpec:
    folder: str
    model: str
    revision: str
    license: str
    files: tuple[ModelFile, ...]


VOSK_ARCHIVE = ModelFile(f"{VOSK_NAME}.zip", VOSK_SHA256, (VOSK_PRIMARY, VOSK_MIRROR))

MODEL_SPECS = {
    "silero-vad": ModelSpec(
        "silero-vad", "snakers4/silero-vad", SILERO_REVISION, "MIT", (
            ModelFile("silero_vad.onnx", "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3",
                      (f"{SILERO_BASE}/src/silero_vad/data/silero_vad.onnx",)),
            ModelFile("LICENSE", "2e63e9a38b6e8fc0c7bc37ce174caca1862870856c6daf5697cfb785e925520b",
                      (f"{SILERO_BASE}/LICENSE",), runtime=False),
        ),
    ),
    "gigaam-v4": ModelSpec(
        "gigaam-v4-ctc-int8", "ai-babai/gigaam-v4-onnx / ctc-e2e", V4_REVISION, "MIT", (
            ModelFile("model.int8.onnx", "0f61ec8ca69517cb68e24531c5000053b80ab84cf7071cc294571edfae493462",
                      (f"{V4_BASE}/ctc-e2e/model.int8.onnx?download=true",)),
            ModelFile("tokens.txt", "c6a37fab667d53c37e66835c90083808daa116c3993c5e93ce518b5a3896de6e",
                      (f"{V4_BASE}/ctc-e2e/tokens.txt?download=true",)),
            ModelFile("README.md", "bb5f476438fa61c5e9ab1709805ace2b3644c35c6247863f2354539ed308793b",
                      (f"{V4_BASE}/README.md",), runtime=False),
            ModelFile("LICENSE", "d02ed0afc408cb4ed5eb34b233096ad8c3db8b6751cd9385276a6725dbf92925",
                      (f"{V4_BASE}/LICENSE",), runtime=False),
        ),
    ),
    "gigaam-v3": ModelSpec(
        "gigaam-v3-rnnt-int8", "istupakov/gigaam-v3-onnx / v3_rnnt", V3_REVISION, "MIT", (
            ModelFile("v3_rnnt_encoder.int8.onnx", "fee39808a937beb46e870bb45c306e89e587f5b57db85c6c7627adcd30b767b8",
                      (f"{V3_BASE}/v3_rnnt_encoder.int8.onnx?download=true",)),
            ModelFile("v3_rnnt_decoder.int8.onnx", "b9ad90cf00a5619d7fe23b054d307406d8ab37b4b1556857690a65c2aba36c30",
                      (f"{V3_BASE}/v3_rnnt_decoder.int8.onnx?download=true",)),
            ModelFile("v3_rnnt_joint.int8.onnx", "343e49187edf9afce666b8e37e43b976a67861723d113bdc59e79ec5be796491",
                      (f"{V3_BASE}/v3_rnnt_joint.int8.onnx?download=true",)),
            ModelFile("v3_vocab.txt", "a9143c30844d3c0bee3e9e927e4084774eb1b9eeaafc473b2c4521e4911a7c07",
                      (f"{V3_BASE}/v3_vocab.txt",)),
            ModelFile("config.json", "0641fcf73f4af791c73f05083e38a658ff5dcbee3534a0c61396c10f4b97f0fe",
                      (f"{V3_BASE}/config.json",)),
            ModelFile("README.md", "5fe26483daa57aaccaa0b59981c0787951df3fc90444f26c7c454dc4342f9f57",
                      (f"{V3_BASE}/README.md",), runtime=False),
            ModelFile("LICENSE", "d02ed0afc408cb4ed5eb34b233096ad8c3db8b6751cd9385276a6725dbf92925",
                      (GIGAAM_LICENSE,), runtime=False),
        ),
    ),
}
ENGINES = ("hybrid", "vosk", "gigaam-v3", "gigaam-v4")


def required_models(engine=DEFAULT_ENGINE):
    """Extra models accompanying Vosk, which is required for every engine."""
    if engine not in ENGINES:
        raise ValueError(f"Unknown voice engine: {engine}")
    if engine == "hybrid":
        return (MODEL_SPECS["silero-vad"], MODEL_SPECS["gigaam-v4"], MODEL_SPECS["gigaam-v3"])
    return () if engine == "vosk" else (MODEL_SPECS["silero-vad"], MODEL_SPECS[engine])


def file_digest(path):
    value = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def verified_model_files(root, spec, *, include_notices=False):
    """Explicit local verification; no network, imports or automatic repair."""
    folder = Path(root) / spec.folder
    return all((folder / item.name).is_file() and file_digest(folder / item.name) == item.sha256
               for item in spec.files if item.runtime or include_notices)
