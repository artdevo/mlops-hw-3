"""Поиск по базе знаний: плотный (Qdrant) + опционально точное совпадение ID-токенов + опциональный слот организации.

Фильтры (status=current, active, scope/tenant/role) применяются в самом запросе к Qdrant ДО передачи текста модели;
затем каждый найденный чанк сверяется с Postgres (источник истины: активность, текст) и повторно проверяется по правилам
доступа. Расхождения не молчат: они попадают в trace['dropped'].
Слот организации (tenant_slot > 0, см. app/rag/slot.py) ДОБАВЛЯЕТ документ организации/оператора, не вытесняя результаты; доступ — те же ограничения.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from .access import describe_filter, qdrant_filter, qdrant_scoped_filter, visible
from .embeddings import Embedder
from .ingest import collection_name
from .lexical import extract_codes, fuse, lexical_hits
from .slot import merge_slot

COLUMNS = "chunk_id, document_id, version, status, scope, tenant_id, source_kind, title, text"


class SearchUnavailable(Exception):
    """Недоступен индекс или модель эмбеддингов. Вызывающий код превращает это в контролируемую ошибку инструмента."""


@dataclass
class Hit:
    chunk_id: str
    document_id: str
    version: int
    title: str
    text: str
    scope: str
    source_kind: str
    score: float
    via: str               # dense | lexical | tenant_slot


@dataclass
class SearchResult:
    hits: list[Hit]
    trace: dict[str, Any] = field(default_factory=dict)


class _Row:
    """Лёгкая обёртка строки БД под интерфейс lexical_hits."""
    def __init__(self, r: dict):
        self.__dict__.update(r)


async def _rows(pool, corpus: str, chunk_ids: list[str] | None = None) -> list[dict]:
    async with pool.connection() as conn:
        if chunk_ids is None:
            cur = await conn.execute(f"SELECT {COLUMNS} FROM app.chunks WHERE corpus = %s AND active "
                                     f"AND status = 'current'", (corpus,))
        else:
            cur = await conn.execute(f"SELECT {COLUMNS} FROM app.chunks WHERE corpus = %s AND chunk_id = ANY(%s) "
                                     f"AND active AND status = 'current'", (corpus, chunk_ids))
        return list(await cur.fetchall())


def _hit(r: dict, score: float, via: str) -> Hit:
    return Hit(r["chunk_id"], r["document_id"], r["version"], r["title"], r["text"], r["scope"],
               r["source_kind"], score, via)


async def search(*, pool, qdrant, embedder: Embedder, corpus: str, tenant_id: str, role: str, query: str,
                 top_k: int, lexical_boost: bool, tenant_slot: int = 0) -> SearchResult:
    trace: dict[str, Any] = {"query": query, "corpus": corpus, "collection": collection_name(corpus),
                             "index_version": f"{collection_name(corpus)}|{getattr(embedder, 'model_name', '?')}",
                             "filter": describe_filter(tenant_id, role), "top_k": top_k,
                             "lexical_boost": lexical_boost, "tenant_slot": tenant_slot, "dropped": []}
    try:
        vector = (await embedder.embed([query]))[0]
        res = await qdrant.query_points(collection_name=collection_name(corpus), query=vector,
                                        query_filter=qdrant_filter(tenant_id, role), limit=top_k, with_payload=True)
        points = list(res.points)
        slot_points: list = []
        if tenant_slot > 0:
            sres = await qdrant.query_points(collection_name=collection_name(corpus), query=vector,
                                             query_filter=qdrant_scoped_filter(tenant_id, role), limit=tenant_slot,
                                             with_payload=True)
            slot_points = list(sres.points)
        ids = [p.payload["chunk_id"] for p in [*points, *slot_points]]
        rows = {r["chunk_id"]: r for r in await _rows(pool, corpus, ids)}
        lexical_pool = await _rows(pool, corpus) if lexical_boost else []
    except Exception as e:  # noqa: BLE001 — любая недоступность зависимости -> контролируемая ошибка
        raise SearchUnavailable(f"{type(e).__name__}: {e}") from e

    def validate(pts: list, via: str) -> list[Hit]:
        out: list[Hit] = []
        for p in pts:
            cid = p.payload["chunk_id"]
            r = rows.get(cid)
            if r is None:
                trace["dropped"].append({"chunk_id": cid, "reason": "inactive_or_missing_in_postgres"})
            elif not visible(r["scope"], r["tenant_id"], tenant_id, role):
                trace["dropped"].append({"chunk_id": cid, "reason": "ACCESS_VIOLATION_FROM_INDEX"})
            else:
                out.append(_hit(r, float(p.score), via))
        return out

    dense = validate(points, "dense")
    slot_hits = validate(slot_points, "tenant_slot")
    trace["dense"] = [{"chunk_id": h.chunk_id, "score": round(h.score, 4)} for h in dense]

    lexical: list[Hit] = []
    if lexical_boost:
        trace["codes"] = extract_codes(query)
        visible_rows = [_Row(r) for r in lexical_pool if visible(r["scope"], r["tenant_id"], tenant_id, role)]
        lexical = [_hit(r.__dict__, 1.0, "lexical") for r in lexical_hits(visible_rows, query)]
    trace["lexical"] = [h.chunk_id for h in lexical]

    final = fuse(lexical, dense, top_k)
    final, slot_info = merge_slot(final, slot_hits, tenant_slot)
    if tenant_slot > 0:
        trace["slot"] = {"candidates": [{"chunk_id": h.chunk_id, "score": round(h.score, 4)} for h in slot_hits], **slot_info}
    trace["final"] = [{"chunk_id": h.chunk_id, "document_id": h.document_id, "version": h.version, "via": h.via}
                      for h in final]
    return SearchResult(final, trace)


def hit_dict(h: Hit) -> dict:
    return asdict(h)
