"""make seed (часть приложения): идемпотентная индексация документов.
Документы -> app.chunks (Postgres) + векторы -> Qdrant. Повтор не создаёт дублей; старые версии остаются, но неактивны.
Состояние домена загружает отдельная команда `python -m domain_service.seed` (см. Makefile).

  python -m scripts.seed                                  # основной корпус из DATA_DIR/knowledge.jsonl
  python -m scripts.seed --corpus update_exp --knowledge /data/variants/knowledge.jsonl   # копия для эксперимента
  python -m scripts.seed --recreate                       # пересоздать коллекцию (например, после смены модели)
"""
import argparse
import asyncio
import json
from pathlib import Path

from qdrant_client import AsyncQdrantClient

from app.db import apply_schema, create_pool
from app.rag.embeddings import Embedder
from app.rag.ingest import ingest
from app.settings import Env, load_agent_config


async def main() -> None:
    env = Env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", default=None, help="имя корпуса (по умолчанию из конфигурации агента)")
    ap.add_argument("--knowledge", default=str(Path(env.data_dir) / "knowledge.jsonl"))
    ap.add_argument("--recreate", action="store_true")
    args = ap.parse_args()
    cfg = load_agent_config(env.default_config)
    corpus = args.corpus or cfg.retrieval.corpus

    pool = await create_pool(env.database_url)
    qdrant = AsyncQdrantClient(url=env.qdrant_url)
    try:
        await apply_schema(pool)
        stats = await ingest(pool, qdrant, Embedder(cfg.embedding.model), args.knowledge, corpus, args.recreate)
    finally:
        await qdrant.close()
        await pool.close()
    print("app seed:", json.dumps(stats, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
