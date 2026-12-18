"""make reindex-memory: пересобирает векторный индекс памяти из Postgres. Переносятся только не удалённые факты."""
import asyncio
import json

from qdrant_client import AsyncQdrantClient

from app.db import create_pool
from app.memory.index import rebuild
from app.rag.embeddings import Embedder
from app.settings import Env, load_agent_config


async def main() -> None:
    env = Env()
    cfg = load_agent_config(env.default_config)
    pool, qdrant = await create_pool(env.database_url), AsyncQdrantClient(url=env.qdrant_url)
    try:
        print("memory reindex:", json.dumps(await rebuild(pool, qdrant, Embedder(cfg.embedding.model))))
    finally:
        await qdrant.close()
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
