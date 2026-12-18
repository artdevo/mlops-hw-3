"""make demo-update: обновление документа в КОПИИ данных (отдельный корпус demo_update; рабочий корпус main не затрагивается).

Показывает: (1) до обновления поиск отдаёт текущую версию; (2) после добавления новой версии старые фрагменты получают active=false
и перестают участвовать в поиске; (3) повторная индексация той же версии не создаёт дубликатов.
"""
import asyncio
import json
import pathlib
import tempfile

from qdrant_client import AsyncQdrantClient

from app.db import apply_schema, create_pool
from app.rag.embeddings import Embedder
from app.rag.ingest import ingest
from app.rag.search import search
from app.settings import Env, load_agent_config

DOC, QUERY, CORPUS = "deleted_retention", "Сколько дней хранится корзина на Team?", "demo_update"


async def main() -> None:
    env = Env()
    cfg = load_agent_config(env.default_config)
    base = pathlib.Path(env.data_dir) / "knowledge.jsonl"
    docs = [json.loads(l) for l in base.read_text(encoding="utf-8").splitlines() if l.strip()]
    cur = max((d for d in docs if d["document_id"] == DOC and d["status"] == "current"), key=lambda d: d["version"])
    new = {**cur, "version": cur["version"] + 1, "text": cur["text"].replace("Team — 30 дней", "Team — 45 дней")}
    if new["text"] == cur["text"]:
        new["text"] += " Обновление: срок для Team увеличен до 45 дней."
    tmp = pathlib.Path(tempfile.mkdtemp()) / "knowledge_updated.jsonl"
    tmp.write_text("\n".join(json.dumps(d, ensure_ascii=False) for d in [*docs, new]) + "\n", encoding="utf-8")

    pool, qdrant, emb = await create_pool(env.database_url), AsyncQdrantClient(url=env.qdrant_url), Embedder(cfg.embedding.model)

    async def top(title: str) -> None:
        r = await search(pool=pool, qdrant=qdrant, embedder=emb, corpus=CORPUS, tenant_id="aurora", role="user", query=QUERY,
                         top_k=4, lexical_boost=False)
        hit = next((h for h in r.hits if h.document_id == DOC), None)
        print(f"{title}: {hit.document_id}@{hit.version}: {hit.text[:90]}…" if hit else f"{title}: документ не найден")

    async def chunks() -> None:
        async with pool.connection() as conn:
            cur_ = await conn.execute("SELECT version, status, active FROM app.chunks WHERE corpus=%s AND document_id=%s ORDER BY version",
                                      (CORPUS, DOC))
            print("   фрагменты в БД:", [(r["version"], r["status"], "active" if r["active"] else "inactive") for r in await cur_.fetchall()])

    try:
        await apply_schema(pool)
        print("1) индексация исходных данных:", json.dumps(await ingest(pool, qdrant, emb, base, CORPUS), ensure_ascii=False))
        await top("   до обновления")
        await chunks()
        print(f"2) добавлена версия {new['version']} документа {DOC} (копия данных {tmp}):",
              json.dumps(await ingest(pool, qdrant, emb, tmp, CORPUS), ensure_ascii=False))
        await top("   после обновления")
        await chunks()
        again = await ingest(pool, qdrant, emb, tmp, CORPUS)
        print("3) повторная индексация той же версии:", json.dumps(again, ensure_ascii=False), "(число фрагментов не изменилось)")
        await chunks()
    finally:
        await qdrant.close()
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
