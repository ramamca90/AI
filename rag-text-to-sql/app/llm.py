"""Thin wrapper around the OpenAI SDK (chat + embeddings)."""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

import numpy as np
from openai import OpenAI

from app.config import get_settings


@lru_cache
def client() -> OpenAI:
    key = get_settings().openai_api_key
    if not key:
        raise RuntimeError("OPENAI_API_KEY is not set (see .env.example)")
    return OpenAI(api_key=key)


def embed(texts: list[str], batch_size: int = 96) -> np.ndarray:
    """Return L2-normalised embedding vectors, shape (n, dim)."""
    model = get_settings().embedding_model
    vectors: list[list[float]] = []
    for i in range(0, len(texts), batch_size):
        resp = client().embeddings.create(model=model, input=texts[i : i + batch_size])
        vectors.extend(d.embedding for d in resp.data)
    arr = np.asarray(vectors, dtype=np.float32)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    return arr / np.clip(norms, 1e-12, None)


def chat_json(system: str, user: str, temperature: float = 0.0) -> dict[str, Any]:
    """Chat completion constrained to a JSON object response."""
    resp = client().chat.completions.create(
        model=get_settings().chat_model,
        temperature=temperature,
        response_format={"type": "json_object"},
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
    )
    return json.loads(resp.choices[0].message.content or "{}")
