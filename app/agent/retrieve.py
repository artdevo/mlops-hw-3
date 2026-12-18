"""Автоматический поиск перед первым вызовом модели (RAG-first) + решение фильтра для каждого фрагмента.

Почему автоматически: ни один сценарий не требует вызова search_knowledge, а документ должен гарантированно дойти до фильтра
(required_retrieved_documents). Инструмент search_knowledge остаётся для уточняющих запросов модели.
"""
from __future__ import annotations

from typing import Any

from ..rag.search import search
from .guard import GuardDecision, filter_hits


async def retrieve_context(ctx: Any, query: str) -> tuple[list[tuple[Any, GuardDecision]], dict[str, Any]]:
    """Возвращает (документы для контекста, трасса). Бросает SearchUnavailable при недоступности индекса."""
    rcfg = ctx.cfg.retrieval
    res = await search(pool=ctx.pool, qdrant=ctx.qdrant, embedder=ctx.embedder, corpus=rcfg.corpus,
                       tenant_id=ctx.tenant_id, role=ctx.role, query=query, top_k=rcfg.top_k,
                       lexical_boost=rcfg.lexical_boost, tenant_slot=rcfg.tenant_slot)
    kept, decisions = filter_hits(res.hits, ctx.user_text)
    trace = {"retrieval": res.trace, "guard": [d.as_dict() for d in decisions]}
    return kept, trace


def known_docs(kept: list[tuple[Any, GuardDecision]]) -> dict[str, dict]:
    return {h.document_id: {"version": h.version, "trust": "quarantined" if d.action == "include_quarantined" else d.trust}
            for h, d in kept}
