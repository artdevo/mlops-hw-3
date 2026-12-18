"""Подготовка запроса: история, память, автоматический поиск документов, решение фильтра, сборка контекста и зависимостей цикла."""
from __future__ import annotations

import time
from typing import Any

from . import store
from .agent.context import build_messages
from .agent.loop import AgentDeps, AgentInput
from .agent.retrieve import known_docs, retrieve_context
from .auth import Identity
from .memory import store as memory_store
from .rag.search import SearchUnavailable
from .runner import Prepared, RequestCtx
from .tools.registry import ToolContext, execute_tool
from .tools.schemas import openai_tool_specs


def make_prepare(state: Any, who: Identity):
    async def prepare(rc: RequestCtx) -> Prepared:
        cfg = state.config
        trace: list[tuple[str, Any]] = []
        stages: list[dict] = []

        def stage(name: str, t0: float, **attrs) -> float:
            t1 = time.time()
            stages.append({"name": name, "start": t0, "end": t1, "attrs": attrs})
            return (t1 - t0) * 1000

        t0 = time.time()
        history = await store.load_history(state.pool, rc.conversation_id)
        trace.append(("history", {"messages": len(history), "duration_ms": stage("prepare.history", t0)}))

        memory: list[dict] = []
        t0 = time.time()
        try:
            memory, mem_trace = await memory_store.relevant(state.pool, state.qdrant, state.embedder, who.ns, who.user_id,
                                                            rc.user_text, cfg.memory.top_k)
        except Exception as e:  # noqa: BLE001 — память недоступна: отвечаем без неё, но это видно в трассе
            mem_trace = {"error": type(e).__name__}
        mem_trace["duration_ms"] = stage("prepare.memory", t0)
        trace.append(("memory", mem_trace))

        async def create_proposal(content: dict) -> dict:
            p = await store.create_proposal(state.pool, who.ns, rc.conversation_id, who.user_id, content)
            rc.emit("proposal", p)           # клиент получает id и содержимое для подтверждения
            return {"proposal_id": p["proposal_id"], "version": p["version"], "content": p["content"]}

        tctx = ToolContext(token=who.token, ns=who.ns, user_id=who.user_id, tenant_id=who.tenant_id, role=who.role,
                           user_text=rc.user_text, pool=state.pool, qdrant=state.qdrant, embedder=state.embedder,
                           domain=state.domain, cfg=cfg, create_proposal=create_proposal)
        kept, docs_unavailable = [], False
        t0 = time.time()
        try:
            kept, rtrace = await retrieve_context(tctx, rc.user_text)
            rtrace["retrieval"]["duration_ms"] = stage("prepare.retrieval", t0, docs=len(kept))
            trace.append(("retrieval", rtrace["retrieval"]))
            trace.append(("guard", rtrace["guard"]))
        except SearchUnavailable as e:
            docs_unavailable = True
            trace.append(("retrieval", {"error": str(e)[:200], "duration_ms": stage("prepare.retrieval", t0, error=True)}))

        messages, ctx_trace = build_messages(system_prompt=cfg.prompt, history=history, memory=memory, documents=kept,
                                             user_text=rc.user_text, budget_chars=cfg.limits.context_budget_chars,
                                             docs_unavailable=docs_unavailable,
                                             user_context=f"пользователь {who.user_id}, организация {who.tenant_id}, роль {who.role}")
        trace.append(("context", ctx_trace))
        agent_input = AgentInput(messages=messages, tools=openai_tool_specs(), model=cfg.llm.model or state.env.llm_model,
                                 prompt_version=cfg.version, llm=cfg.llm, limits=cfg.limits, pricing=cfg.pricing,
                                 known_docs=known_docs(kept))

        async def run_tool(name: str, raw_args: str, deadline: float):
            return await execute_tool(tctx, name, raw_args, deadline)
        return Prepared(agent_input, AgentDeps(provider=state.provider, execute_tool=run_tool), trace, stages)
    return prepare
