"""Frozen pretrained sentence embeddings; local CPU inference, no training.

The publisher's quantized transformer returns token embeddings. Its declared
SentenceTransformer pooling is attention-mask-weighted mean pooling (128 tokens).
We then L2-normalize for cosine nearest-example routing. No remote code is loaded.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
import threading
from typing import Sequence

import numpy as np


MODEL_ID = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
MODEL_REVISION = "e8f8c211226b894fcb81acc59f3b34ba3efd5f42"
MODEL_DIMENSION = 384
MAX_TOKENS = 128
DEFAULT_MODEL_PATH = Path(__file__).resolve().parents[2] / "artifacts" / "intent-router"
# Digests from the publisher's immutable Hugging Face repository revision.
MODEL_FILES = {
    "model.onnx": {
        "source": "onnx/model_quint8_avx2.onnx",
        "sha256": "98a01d88b7de996cdea58c32ca71208c09968d143798814b2ea09d3439dc334f",
        "size": 118453870,
    },
    "tokenizer.json": {
        "source": "tokenizer.json",
        "sha256": "2c3387be76557bd40970cec13153b3bbf80407865484b209e655e5e4729076b8",
        "size": 9081518,
    },
    "pooling_config.json": {
        "source": "1_Pooling/config.json",
        "git_blob_sha1": "d1514c3162bbe87b343f565fadc62e6c06f04f03",
        "size": 190,
    },
    "sentence_bert_config.json": {
        "source": "sentence_bert_config.json",
        "git_blob_sha1": "5fd10429389515d3e5cccdeda08cae5fea1ae82e",
        "size": 53,
    },
    "README.md": {
        "source": "README.md",
        "git_blob_sha1": "6bedb7f3622d56b7020f33ab93f6996d33242043",
        "size": 3888,
    },
}


class EmbeddingUnavailable(RuntimeError):
    """The explicitly installed semantic model cannot be used."""


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_model_file(path: Path, spec: dict) -> bool:
    if not path.is_file() or path.stat().st_size != spec["size"]:
        return False
    if "sha256" in spec:
        return file_sha256(path) == spec["sha256"]
    content = path.read_bytes()
    return (
        hashlib.sha1(
            b"blob " + str(len(content)).encode() + b"\0" + content
        ).hexdigest()
        == spec["git_blob_sha1"]
    )


class SentenceEncoder:
    """Small frozen multilingual sentence encoder; load once and reuse.

    The tokenizer and ONNX session are serialized by a lock to bound CPU usage
    across simultaneous clients and avoid mutable-tokenizer races.
    """

    model_id = MODEL_ID
    revision = MODEL_REVISION
    dimension = MODEL_DIMENSION

    def __init__(self, model_path: str | Path | None = None, *, batch_size: int = 32):
        self.model_path = (
            Path(model_path) if model_path is not None else DEFAULT_MODEL_PATH
        )
        self.batch_size = max(1, min(int(batch_size), 64))
        self._lock = threading.RLock()
        self._session = None
        self._tokenizer = None

    def _load(self):
        if self._session is not None:
            return
        for filename in ("model.onnx", "tokenizer.json"):
            if not verify_model_file(self.model_path / filename, MODEL_FILES[filename]):
                raise EmbeddingUnavailable(
                    "Модель смыслов не установлена или повреждена. "
                    "Запустите .venv\\Scripts\\python.exe scripts\\setup_semantic_model.py"
                )
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as exc:
            raise EmbeddingUnavailable(
                "Установите зависимости onnxruntime и tokenizers из requirements.lock"
            ) from exc
        try:
            tokenizer = Tokenizer.from_file(str(self.model_path / "tokenizer.json"))
            pad_id = tokenizer.token_to_id("<pad>")
            if pad_id is None:
                raise ValueError("Pinned tokenizer has no <pad> token")
            tokenizer.enable_truncation(max_length=MAX_TOKENS)
            tokenizer.enable_padding(pad_id=pad_id, pad_token="<pad>")
            options = ort.SessionOptions()
            options.intra_op_num_threads = 2
            options.inter_op_num_threads = 1
            session = ort.InferenceSession(
                str(self.model_path / "model.onnx"),
                sess_options=options,
                providers=["CPUExecutionProvider"],
            )
            names = {item.name for item in session.get_inputs()}
            if not {"input_ids", "attention_mask"}.issubset(names):
                raise ValueError("Unexpected ONNX input signature")
            if names - {"input_ids", "attention_mask", "token_type_ids"}:
                raise ValueError("Unexpected ONNX input names")
            self._tokenizer, self._session = tokenizer, session
        except Exception as exc:
            raise EmbeddingUnavailable(
                f"Не удалось открыть локальную модель смыслов: {exc}"
            ) from exc

    def encode(self, texts: Sequence[str]) -> np.ndarray:
        if isinstance(texts, str):
            raise TypeError("encode expects a sequence of texts, not one string")
        texts = list(texts)
        if not texts:
            return np.empty((0, MODEL_DIMENSION), dtype=np.float32)
        if not all(isinstance(value, str) and value.strip() for value in texts):
            raise ValueError("Texts must be nonempty strings")
        result = []
        with self._lock:
            self._load()
            input_names = {item.name for item in self._session.get_inputs()}
            for start in range(0, len(texts), self.batch_size):
                encoded = self._tokenizer.encode_batch(
                    texts[start : start + self.batch_size]
                )
                inputs = {
                    "input_ids": np.asarray(
                        [item.ids for item in encoded], dtype=np.int64
                    ),
                    "attention_mask": np.asarray(
                        [item.attention_mask for item in encoded], dtype=np.int64
                    ),
                }
                if "token_type_ids" in input_names:
                    inputs["token_type_ids"] = np.asarray(
                        [item.type_ids for item in encoded], dtype=np.int64
                    )
                token_embeddings = self._session.run(None, inputs)[0]
                if (
                    token_embeddings.ndim != 3
                    or token_embeddings.shape[2] != MODEL_DIMENSION
                ):
                    raise EmbeddingUnavailable(
                        "Неожиданная размерность выхода модели смыслов"
                    )
                mask = inputs["attention_mask"].astype(np.float32)[..., None]
                embeddings = (token_embeddings * mask).sum(axis=1) / np.maximum(
                    mask.sum(axis=1), 1
                )
                embeddings = embeddings.astype(np.float32)
                norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
                if not np.isfinite(embeddings).all() or np.any(norms < 1e-9):
                    raise EmbeddingUnavailable(
                        "Модель смыслов вернула некорректный вектор"
                    )
                result.append(embeddings / norms)
        return np.concatenate(result, axis=0)
