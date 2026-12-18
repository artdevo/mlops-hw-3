"""Память пользователя. Источник истины — app.memory_facts (Postgres): владелец, стабильный id, версия, признак удаления.

Порядок операций: сначала транзакция в Postgres, затем best-effort обновление индекса. Если индекс недоступен, факт
сохранён (indexed=false) и появится в поиске после пересборки (`make reindex-memory`). Читается память через индекс,
но КАЖДАЯ запись сверяется с Postgres (app.policy.reconcile_memory), поэтому отставший индекс не вернёт удалённое.
Сбой stale_vector_memory (TEST_MODE) пропускает удаление из индекса один раз.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from ..policy import reconcile_memory
from . import index

log = logging.getLogger("nimbusdesk.memory")


class MemoryNotFound(Exception):
    pass


async def _consume_fault(conn, ns: str, fault: str) -> bool:
    cur = await conn.execute("UPDATE app.faults SET remaining = remaining - 1 WHERE ns=%s AND type=%s AND remaining > 0 "
                             "RETURNING remaining", (ns, fault))
    return await cur.fetchone() is not None


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {"id": str(row["id"]), "key": row["key"], "value": row["value"], "version": row["version"]}


async def remember(pool, qdrant, embedder, ns: str, user_id: str, key: str, value: str) -> tuple[dict, bool, bool]:
    """Создать или заменить факт по ключу. Возвращает (факт, создан_ли_новый, проиндексирован_ли)."""
    async with pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute("SELECT * FROM app.memory_facts WHERE ns=%s AND user_id=%s AND key=%s AND NOT deleted "
                                     "FOR UPDATE", (ns, user_id, key))
            row = await cur.fetchone()
            if row:
                cur = await conn.execute("UPDATE app.memory_facts SET value=%s, version=version+1, updated_at=now() "
                                         "WHERE id=%s RETURNING *", (value, row["id"]))
                created = False
            else:
                cur = await conn.execute("INSERT INTO app.memory_facts (id, ns, user_id, key, value) "
                                         "VALUES (%s,%s,%s,%s,%s) RETURNING *", (uuid.uuid4(), ns, user_id, key, value))
                created = True
            fact = await cur.fetchone()
    indexed = await _try_index(qdrant, embedder, fact)
    return _public(fact), created, indexed


async def update(pool, qdrant, embedder, ns: str, user_id: str, key: str, value: str) -> tuple[dict, bool]:
    async with pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute("UPDATE app.memory_facts SET value=%s, version=version+1, updated_at=now() "
                                     "WHERE ns=%s AND user_id=%s AND key=%s AND NOT deleted RETURNING *",
                                     (value, ns, user_id, key))
            fact = await cur.fetchone()
    if fact is None:
        raise MemoryNotFound(key)
    return _public(fact), await _try_index(qdrant, embedder, fact)


async def delete(pool, qdrant, ns: str, user_id: str, key: str) -> bool:
    """Мягкое удаление в Postgres + удаление из индекса. Возвращает, дошло ли удаление до индекса."""
    async with pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute("UPDATE app.memory_facts SET deleted=true, version=version+1, updated_at=now() "
                                     "WHERE ns=%s AND user_id=%s AND key=%s AND NOT deleted RETURNING *",
                                     (ns, user_id, key))
            fact = await cur.fetchone()
            if fact is None:
                raise MemoryNotFound(key)
            skip_index = await _consume_fault(conn, ns, "stale_vector_memory")
    if skip_index:                       # инжектированный сбой: индекс остаётся устаревшим
        return False
    try:
        await index.delete(qdrant, str(fact["id"]))
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("memory index delete failed: %s", type(e).__name__)
        return False


async def list_live(pool, ns: str, user_id: str) -> list[dict]:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT * FROM app.memory_facts WHERE ns=%s AND user_id=%s AND NOT deleted ORDER BY key",
                                 (ns, user_id))
        return [_public(r) for r in await cur.fetchall()]


async def relevant(pool, qdrant, embedder, ns: str, user_id: str, query: str, top_k: int) -> tuple[list[dict], dict]:
    """Релевантные факты для контекста + трасса сверки. Бросает исключение при недоступности индекса."""
    points = await index.search(qdrant, embedder, user_id, ns, query, top_k)
    ids = [uuid.UUID(p["fact_id"]) for p in points]
    rows: dict[str, dict] = {}
    if ids:
        async with pool.connection() as conn:
            cur = await conn.execute("SELECT id, ns, user_id, key, value, version, deleted FROM app.memory_facts "
                                     "WHERE id = ANY(%s)", (ids,))
            rows = {str(r["id"]): r for r in await cur.fetchall()}
    kept, dropped = reconcile_memory(points, rows, user_id, ns)
    return kept, {"index_hits": len(points), "kept": [k["key"] for k in kept], "dropped": dropped}


async def _try_index(qdrant, embedder, fact: dict) -> bool:
    try:
        await index.upsert(qdrant, embedder, fact)
        return True
    except Exception as e:  # noqa: BLE001 — истина уже в Postgres; индекс восстановит reindex
        log.warning("memory index upsert failed: %s", type(e).__name__)
        return False
