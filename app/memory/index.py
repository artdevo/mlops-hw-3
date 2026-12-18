"""Векторный индекс памяти (Qdrant, коллекция `memory`). Это ИНДЕКС, не источник истины: истина — app.memory_facts.
Payload: fact_id, version, user_id, ns. Любой поиск фильтруется по user_id и ns; результат дополнительно сверяется с Postgres."""
from __future__ import annotations

from typing import Any

from qdrant_client import AsyncQdrantClient, models as m

COLLECTION = "memory"


def fact_text(key: str, value: str) -> str:
    return f"{key}: {value}"


async def ensure_collection(qdrant: AsyncQdrantClient, dim: int) -> None:
    if not await qdrant.collection_exists(COLLECTION):
        await qdrant.create_collection(COLLECTION, vectors_config=m.VectorParams(size=dim, distance=m.Distance.COSINE))


async def upsert(qdrant: AsyncQdrantClient, embedder, fact: dict[str, Any]) -> None:
    vec = (await embedder.embed([fact_text(fact["key"], fact["value"])]))[0]
    await ensure_collection(qdrant, len(vec))
    await qdrant.upsert(COLLECTION, points=[m.PointStruct(
        id=str(fact["id"]), vector=vec,
        payload={"fact_id": str(fact["id"]), "version": fact["version"], "user_id": fact["user_id"], "ns": fact["ns"]})],
        wait=True)


async def delete(qdrant: AsyncQdrantClient, fact_id: str) -> None:
    await qdrant.delete(COLLECTION, points_selector=m.PointIdsList(points=[str(fact_id)]), wait=True)


async def search(qdrant: AsyncQdrantClient, embedder, user_id: str, ns: str, query: str, top_k: int) -> list[dict[str, Any]]:
    vec = (await embedder.embed([query]))[0]
    flt = m.Filter(must=[m.FieldCondition(key="user_id", match=m.MatchValue(value=user_id)),
                         m.FieldCondition(key="ns", match=m.MatchValue(value=ns))])
    res = await qdrant.query_points(COLLECTION, query=vec, query_filter=flt, limit=top_k, with_payload=True)
    return [{"fact_id": p.payload["fact_id"], "version": p.payload["version"], "score": float(p.score)}
            for p in res.points]


async def delete_namespace(qdrant: AsyncQdrantClient, ns: str) -> None:
    if await qdrant.collection_exists(COLLECTION):
        await qdrant.delete(COLLECTION, points_selector=m.FilterSelector(filter=m.Filter(must=[
            m.FieldCondition(key="ns", match=m.MatchValue(value=ns))])), wait=True)


async def rebuild(pool, qdrant: AsyncQdrantClient, embedder) -> dict[str, int]:
    """Пересборка индекса из Postgres: коллекция создаётся заново, переносятся ТОЛЬКО живые (не удалённые) факты."""
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT id, ns, user_id, key, value, version FROM app.memory_facts WHERE NOT deleted")
        facts = list(await cur.fetchall())
    if await qdrant.collection_exists(COLLECTION):
        await qdrant.delete_collection(COLLECTION)
    for f in facts:
        await upsert(qdrant, embedder, f)
    return {"indexed": len(facts)}
