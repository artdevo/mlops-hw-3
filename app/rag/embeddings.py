"""Локальные эмбеддинги (fastembed, ONNX, CPU). Модель берётся из configs/*.yaml и скачивается при сборке образа
(scripts/prefetch_models.py), поэтому запуск не зависит от сети."""
from __future__ import annotations

import asyncio
import os
import threading


class Embedder:
    def __init__(self, model_name: str, cache_dir: str | None = None):
        self.model_name = model_name
        self.cache_dir = cache_dir or os.environ.get("FASTEMBED_CACHE_PATH")
        self._model = None
        self._lock = threading.Lock()

    def _ensure(self):
        with self._lock:
            if self._model is None:
                from fastembed import TextEmbedding
                self._model = TextEmbedding(model_name=self.model_name, cache_dir=self.cache_dir)
            return self._model

    def embed_sync(self, texts: list[str]) -> list[list[float]]:
        model = self._ensure()
        with self._lock:                      # ONNX-сессию не делим между потоками одновременно
            return [[float(x) for x in vec] for vec in model.embed(texts)]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return await asyncio.to_thread(self.embed_sync, texts)
