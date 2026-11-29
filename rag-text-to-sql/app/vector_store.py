"""Minimal local vector store: numpy cosine similarity + JSON persistence.

Embeddings are cached on disk and only recomputed when the documents (or the
embedding model) change, detected via a content fingerprint.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np


@dataclass
class Doc:
    id: str
    kind: str  # "table" | "example" | "glossary"
    text: str
    metadata: dict[str, Any] = field(default_factory=dict)


def fingerprint(docs: list[Doc], model: str) -> str:
    h = hashlib.sha256(model.encode())
    for d in docs:
        h.update(d.id.encode())
        h.update(d.text.encode())
    return h.hexdigest()


class VectorStore:
    def __init__(self, docs: list[Doc], vectors: np.ndarray):
        assert len(docs) == len(vectors)
        self.docs = docs
        self.vectors = vectors.astype(np.float32)

    def search(self, query_vec: np.ndarray, k: int = 5, kind: str | None = None) -> list[tuple[Doc, float]]:
        idx = [i for i, d in enumerate(self.docs) if kind is None or d.kind == kind]
        if not idx:
            return []
        scores = self.vectors[idx] @ query_vec.astype(np.float32)
        order = np.argsort(-scores)[:k]
        return [(self.docs[idx[i]], float(scores[i])) for i in order]

    def save(self, path: Path, fp: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "fingerprint": fp,
            "docs": [asdict(d) for d in self.docs],
            "vectors": self.vectors.round(6).tolist(),
        }
        path.write_text(json.dumps(payload), encoding="utf-8")

    @classmethod
    def load(cls, path: Path, expected_fp: str) -> "VectorStore | None":
        if not path.exists():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("fingerprint") != expected_fp:
            return None
        docs = [Doc(**d) for d in payload["docs"]]
        return cls(docs, np.asarray(payload["vectors"], dtype=np.float32))
