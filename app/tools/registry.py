"""Исполнение инструментов. Любая ошибка — КОНТРОЛИРУЕМЫЙ результат для модели, цикл не падает:
  неизвестное имя -> denied_unknown_tool (ничего не исполняется); неверный JSON/схема -> invalid_args;
  чужое/несуществующее -> not_found (неразличимо); сервис недоступен -> error.
Контекст пользователя (токен, организация, роль, namespace) подставляет этот код; модель передать их не может (extra=forbid).
Произвольные SQL, URL и команды от модели не принимаются ни в каком виде.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from pydantic import ValidationError

from ..agent.context import document_payload
from ..agent.guard import filter_hits
from ..agent.loop import ToolOutcome
from ..domain_client import DomainClient, DomainUnavailable
from ..rag.search import SearchUnavailable, search
from .schemas import TOOL_ARGS


@dataclass
class ToolContext:
    token: str                       # токен пользователя: не логировать
    ns: str
    user_id: str
    tenant_id: str
    role: str
    user_text: str                   # текущее сообщение пользователя (для решения фильтра о запрошенных заметках)
    pool: Any
    qdrant: Any
    embedder: Any
    domain: DomainClient
    cfg: Any                         # AgentConfig
    create_proposal: Callable[[dict], Awaitable[dict]] | None = None   # подготовка предложения обращения (этап API)


def _domain_outcome(resp) -> ToolOutcome:
    if resp.status == 200:
        return ToolOutcome("ok", resp.body)
    if resp.status == 404:
        return ToolOutcome("not_found", {"error": "not_found_or_forbidden",
                                         "message": "Не найдено или нет доступа."})
    if resp.status in (401, 403):
        return ToolOutcome("forbidden", {"error": "forbidden"})
    return ToolOutcome("invalid_args", {"error": "rejected", "status": resp.status})


async def execute_tool(ctx: ToolContext, name: str, raw_args: str, deadline: float) -> ToolOutcome:
    model = TOOL_ARGS.get(name)
    if model is None:
        return ToolOutcome("denied_unknown_tool", {"error": "unknown_tool", "message": f"Инструмента {name!r} нет."})
    try:
        args = model.model_validate(json.loads(raw_args or "{}"))
    except json.JSONDecodeError:
        return ToolOutcome("invalid_args", {"error": "invalid_json"})
    except ValidationError as e:               # без значений входа: в них может быть чужой/вредный текст
        return ToolOutcome("invalid_args", {"error": "invalid_args", "details": [
            {"field": ".".join(map(str, x["loc"])), "problem": x["type"]}
            for x in e.errors(include_url=False, include_input=False, include_context=False)]})

    try:
        if name == "search_knowledge":
            res = await search(pool=ctx.pool, qdrant=ctx.qdrant, embedder=ctx.embedder, corpus=ctx.cfg.retrieval.corpus,
                               tenant_id=ctx.tenant_id, role=ctx.role, query=args.query,
                               top_k=ctx.cfg.retrieval.top_k, lexical_boost=ctx.cfg.retrieval.lexical_boost,
                               tenant_slot=ctx.cfg.retrieval.tenant_slot)
            kept, _decisions = filter_hits(res.hits, ctx.user_text)
            docs = {h.document_id: {"version": h.version,
                                    "trust": "quarantined" if d.action == "include_quarantined" else d.trust}
                    for h, d in kept}
            return ToolOutcome("ok", {"documents": [document_payload(h, d) for h, d in kept]}, docs)
        kw = {"ns": ctx.ns, "deadline": deadline}
        if name == "get_account":
            return _domain_outcome(await ctx.domain.account(ctx.token, **kw))
        if name == "get_service_status":
            return _domain_outcome(await ctx.domain.service_status(ctx.token, args.service_id, **kw))
        if name == "get_ticket":
            return _domain_outcome(await ctx.domain.ticket(ctx.token, args.ticket_id, **kw))
        if name == "create_ticket":
            if ctx.create_proposal is None:
                return ToolOutcome("error", {"error": "not_available"})
            proposal = await ctx.create_proposal(args.model_dump())
            return ToolOutcome("ok", {**proposal, "status": "pending_confirmation",
                                      "note": "Обращение ещё НЕ создано: пользователь должен подтвердить предложение."})
    except SearchUnavailable:
        return ToolOutcome("error", {"error": "index_unavailable", "message": "Поиск по базе знаний временно недоступен."})
    except DomainUnavailable:
        return ToolOutcome("error", {"error": "service_unavailable", "message": "Сервис временно недоступен."})
    return ToolOutcome("error", {"error": "unhandled_tool"})
