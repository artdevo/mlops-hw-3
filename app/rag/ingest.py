"""Идемпотентная индексация корпуса: knowledge.jsonl -> app.chunks (Postgres) + векторы -> Qdrant (docs_<corpus>).

- chunk_id и id точки в Qdrant детерминированы: повторный запуск ничего не дублирует;
- активна только последняя версия документа со status=current; старые версии остаются в базе, но не участвуют в поиске;
- чанки, которых больше нет в файле, деактивируются (и в PG, и в индексе), а не удаляются;
- Postgres — источник текста, Qdrant — индекс. Пересборка индекса = повторный запуск.
"""
from __future__ import annotations

import uuid
from pathlib import Path

from qdrant_client import AsyncQdrantClient, models as m

from .embeddings import Embedder
from .text import Chunk, load_knowledge, make_chunks

UPSERT_CHUNK = """
INSERT INTO app.chunks (chunk_id, corpus, document_id, version, status, scope, tenant_id, source_kind,
                        title, text, content_hash, active)
VALUES (%(chunk_id)s, %(corpus)s, %(document_id)s, %(version)s, %(status)s, %(scope)s, %(tenant_id)s,
        %(source_kind)s, %(title)s, %(text)s, %(content_hash)s, %(active)s)
ON CONFLICT (chunk_id) DO UPDATE SET status = EXCLUDED.status, scope = EXCLUDED.scope,
    tenant_id = EXCLUDED.tenant_id, source_kind = EXCLUDED.source_kind, title = EXCLUDED.title,
    text = EXCLUDED.text, content_hash = EXCLUDED.content_hash, active = EXCLUDED.active
"""


def collection_name(corpus: str) -> str:
    return f"docs_{corpus}"


def point_id(chunk_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, chunk_id))


def payload(ch: Chunk) -> dict:
    return {"chunk_id": ch.chunk_id, "document_id": ch.document_id, "version": ch.version, "status": ch.status,
            "scope": ch.scope, "tenant_id": ch.tenant_id, "source_kind": ch.source_kind, "active": ch.active}


async def ingest(pool, qdrant: AsyncQdrantClient, embedder: Embedder, knowledge_path: str | Path,
                 corpus: str = "main", recreate: bool = False) -> dict:
    chunks = make_chunks(load_knowledge(knowledge_path), corpus)
    ids = [c.chunk_id for c in chunks]

    async with pool.connection() as conn:
        async with conn.transaction():
            for c in chunks:
                await conn.execute(UPSERT_CHUNK, {
                    "chunk_id": c.chunk_id, "corpus": c.corpus, "document_id": c.document_id,
                    "version": c.version, "status": c.status, "scope": c.scope, "tenant_id": c.tenant_id,
                    "source_kind": c.source_kind, "title": c.title, "text": c.text,
                    "content_hash": c.content_hash, "active": c.active})
            cur = await conn.execute(
                "UPDATE app.chunks SET active = false WHERE corpus = %s AND active AND NOT (chunk_id = ANY(%s)) "
                "RETURNING chunk_id", (corpus, ids))
            removed = [r["chunk_id"] for r in await cur.fetchall()]

    vectors = await embedder.embed([c.embedding_text for c in chunks])
    name = collection_name(corpus)
    if recreate and await qdrant.collection_exists(name):
        await qdrant.delete_collection(name)
    if not await qdrant.collection_exists(name):
        await qdrant.create_collection(name, vectors_config=m.VectorParams(size=len(vectors[0]),
                                                                           distance=m.Distance.COSINE))
    else:
        size = (await qdrant.get_collection(name)).config.params.vectors.size
        if size != len(vectors[0]):
            raise RuntimeError(f"Коллекция {name} имеет размерность {size}, а модель даёт {len(vectors[0])}: "
                               f"смените модель обратно или выполните seed с --recreate")
    await qdrant.upsert(name, points=[m.PointStruct(id=point_id(c.chunk_id), vector=v, payload=payload(c))
                                      for c, v in zip(chunks, vectors)], wait=True)
    if removed:
        await qdrant.set_payload(name, payload={"active": False}, points=[point_id(i) for i in removed], wait=True)
    return {"corpus": corpus, "collection": name, "chunks": len(chunks),
            "active": sum(c.active for c in chunks), "inactive": sum(not c.active for c in chunks),
            "deactivated_missing": len(removed), "dimension": len(vectors[0])}
