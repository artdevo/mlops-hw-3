"""Скачивает модели эмбеддингов из configs/*.yaml при сборке образа. Автономный скрипт (без импортов приложения)."""
import os
import pathlib

import yaml
from fastembed import TextEmbedding

root = pathlib.Path(__file__).resolve().parents[1]
models = {yaml.safe_load(p.read_text(encoding="utf-8")).get("embedding", {}).get("model")
          for p in (root / "configs").glob("*.yaml")} - {None}
for name in sorted(models):
    print("prefetch:", name, flush=True)
    TextEmbedding(model_name=name, cache_dir=os.environ.get("FASTEMBED_CACHE_PATH"))
print("ok")
