"""Цикл агента: LLM -> (инструменты -> LLM)* -> ответ. Чистая логика: провайдер и исполнитель инструментов внедряются.

Цикл ничего не пишет в БД: он отдаёт события (AgentEvent), а слой API сохраняет их и транслирует клиенту (SSE).
Виды событий: status, delta, llm_call, tool, sources, final.

Политики:
- до запроса: размер входа (max_input_chars); МЕЖДУ шагами: число шагов, вызовов инструментов, повтор одинакового вызова,
  общий дедлайн; ПОСЛЕ ответа: фактические токены и стоимость.
- повтор вызова LLM (429/5xx/таймаут) — только если клиенту ещё не отправлено ни одного фрагмента текста этого вызова;
  иначе запрос завершается failed/partial: старый неполный текст не склеивается с новым.
- ошибки инструментов (неверные аргументы, запрет, недоступность) возвращаются модели как результат, цикл не падает.
- отмена: asyncio.CancelledError пробрасывается, поток провайдера закрывается; состояние `cancelled` фиксирует слой API.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from ..llm.base import LLMRequest
from ..llm.errors import LLMError, LLMTimeout
from ..settings import LimitsCfg, LLMCfg, PricingCfg

CITATION_RE = re.compile(r"\[([A-Za-z0-9_]+)@(\d+)\]")


@dataclass
class ToolOutcome:
    status: str                                   # ok | invalid_args | forbidden | not_found | error | denied_unknown_tool | blocked_repeat
    result: dict[str, Any]                        # то, что увидит модель
    documents: dict[str, dict] = field(default_factory=dict)   # document_id -> {"version": int, "trust": str} (для ссылок)


@dataclass
class AgentEvent:
    kind: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentInput:
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    model: str
    prompt_version: str
    llm: LLMCfg
    limits: LimitsCfg
    pricing: PricingCfg
    known_docs: dict[str, dict] = field(default_factory=dict)


@dataclass
class AgentDeps:
    provider: Any
    execute_tool: Callable[[str, str, float], Awaitable[ToolOutcome]]   # (имя, сырые аргументы, дедлайн monotonic)
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


def _canon(args: str) -> str:
    try:
        return json.dumps(json.loads(args), sort_keys=True, ensure_ascii=False)
    except ValueError:
        return args


def _cost(pricing: PricingCfg, tin: int, tout: int) -> tuple[float | None, str]:
    if pricing.input_per_1m_tokens is None or pricing.output_per_1m_tokens is None:
        return None, "pricing_not_configured"
    return (tin * pricing.input_per_1m_tokens + tout * pricing.output_per_1m_tokens) / 1_000_000, \
        f"{pricing.currency}; source={pricing.source}; date={pricing.date}"


async def run_agent(inp: AgentInput, deps: AgentDeps) -> AsyncIterator[AgentEvent]:
    clock, lim = deps.clock, inp.limits
    start = clock()
    deadline = start + lim.request_deadline_s
    totals = {"input_tokens": 0, "output_tokens": 0, "llm_calls": 0, "tool_calls": 0, "estimated": False}
    first_text_ms: float | None = None
    known = dict(inp.known_docs)
    seen: Counter = Counter()
    used_tools: set[str] = set()                   # инструменты, вызванные в этом запросе
    messages = list(inp.messages)
    last_text = ""

    def final(status: str, reason: str | None, text: str = "", partial: bool = False,
              sources: dict | None = None) -> AgentEvent:
        cost, note = _cost(inp.pricing, totals["input_tokens"], totals["output_tokens"])
        return AgentEvent("final", {
            "status": status, "reason": reason, "text": text, "partial": partial, "usage": dict(totals),
            "first_text_ms": first_text_ms, "total_ms": (clock() - start) * 1000, "cost": cost, "cost_note": note,
            **(sources or {"sources": [], "invalid_citations": []})})

    if sum(len(str(m.get("content") or "")) for m in messages) > lim.max_input_chars:
        yield final("failed", "limit_input_size")
        return

    for step in range(1, lim.max_steps + 1):
        yield AgentEvent("status", {"phase": "llm", "step": step})
        retry = 0
        while True:
            remaining = deadline - clock()
            if remaining <= 0:
                yield final("failed", "deadline", last_text)
                return
            t_call = clock()
            text, calls, usage, ttft, emitted, err = "", [], (None, None), None, False, None
            deadline_hit = False
            try:
                async with asyncio.timeout(remaining):
                    async for ev in deps.provider.stream(LLMRequest(
                            model=inp.model, messages=messages, tools=inp.tools, temperature=inp.llm.temperature,
                            max_tokens=inp.llm.max_output_tokens, timeout_s=min(inp.llm.timeout_s, remaining))):
                        if ev.kind == "text_delta" and ev.text:
                            chunk = ev.text if text else ev.text.lstrip()   # провайдер может начинать ответ с пробела
                            if not chunk:
                                continue
                            ev.text = chunk
                            if first_text_ms is None:
                                first_text_ms = (clock() - start) * 1000
                            if ttft is None:
                                ttft = (clock() - t_call) * 1000
                            emitted = True
                            text += ev.text
                            yield AgentEvent("delta", {"text": ev.text})
                        elif ev.kind == "tool_call":
                            calls.append(ev.tool_call)
                        elif ev.kind == "usage":
                            usage = (ev.input_tokens, ev.output_tokens)
            except TimeoutError:                 # истёк общий дедлайн запроса (не таймаут провайдера)
                err = LLMTimeout("request deadline")
                deadline_hit = True
            except LLMError as e:
                err = e

            duration = (clock() - t_call) * 1000
            tin, tout = usage
            estimated = tin is None or tout is None
            if err is None and estimated:         # провайдер не сообщил токены: грубая оценка, явно помеченная
                tin = sum(len(str(m.get("content") or "")) for m in messages) // 4
                tout = len(text) // 4
            totals["llm_calls"] += 1
            if err is None:
                totals["input_tokens"] += tin
                totals["output_tokens"] += tout
                totals["estimated"] = totals["estimated"] or estimated
            call_cost, call_cost_note = (None, "llm_error") if err is not None else _cost(inp.pricing, tin, tout)
            yield AgentEvent("llm_call", {
                "cost": call_cost, "cost_note": call_cost_note,
                "step": step, "retry": retry, "model": inp.model, "prompt_version": inp.prompt_version,
                "status": "ok" if err is None else "error", "error": None if err is None else type(err).__name__,
                "input_tokens": tin if err is None else None, "output_tokens": tout if err is None else None,
                "tokens_estimated": estimated and err is None, "ttft_ms": ttft, "duration_ms": duration,
                "output_text": text, "tool_calls": [c.name for c in calls],
                "messages": [dict(m) for m in messages]})   # снимок входа модели (токенов и секретов в нём нет)
            if err is None:
                break
            if deadline_hit:                      # причина — дедлайн; partial, если клиент уже получил часть текста
                yield final("failed", "deadline", text, partial=emitted)
                return
            if emitted:                           # клиент уже получил часть текста: не повторяем, не склеиваем
                yield final("failed", "llm_stream_interrupted", text, partial=True)
                return
            if not getattr(err, "retryable", False):
                yield final("failed", "llm_bad_request")
                return
            if retry >= inp.llm.max_retries:
                yield final("failed", "llm_unavailable")
                return
            wait = getattr(err, "retry_after", None) or min(0.5 * 2 ** retry, 8.0)
            if wait >= deadline - clock():
                yield final("failed", "deadline")
                return
            await deps.sleep(wait)
            retry += 1

        last_text = text or last_text
        if not calls:
            valid, invalid, seen_ids = [], [], set()
            for doc, ver in CITATION_RE.findall(text):
                info = known.get(doc)
                if doc in used_tools:                     # [get_account@1]: ссылка на результат инструмента, а не выдуманный документ
                    continue
                if info and info["version"] == int(ver):
                    if (doc, ver) not in seen_ids:
                        seen_ids.add((doc, ver))
                        valid.append({"document_id": doc, "version": int(ver), "trust": info.get("trust", "reference")})
                else:
                    invalid.append(f"{doc}@{ver}")        # выдуманная или не из контекста ссылка
            src = {"sources": valid, "invalid_citations": invalid}
            yield AgentEvent("sources", src)
            yield final("completed", None, text, sources=src)
            return

        messages.append({"role": "assistant", "content": text or None, "tool_calls": [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}} for c in calls]})
        for c in calls:
            totals["tool_calls"] += 1
            used_tools.add(c.name)
            if totals["tool_calls"] > lim.max_tool_calls:
                yield final("failed", "limit_tool_calls", last_text)
                return
            key = (c.name, _canon(c.arguments))
            seen[key] += 1
            t_tool = clock()
            if seen[key] > lim.max_identical_calls:
                outcome = ToolOutcome("blocked_repeat", {"error": "repeated_call", "message":
                                      "Такой вызов уже выполнялся. Используй полученный результат или ответь пользователю."})
            else:
                try:
                    outcome = await deps.execute_tool(c.name, c.arguments, deadline)
                except Exception as e:  # noqa: BLE001 — сбой инструмента не должен ронять цикл
                    outcome = ToolOutcome("error", {"error": "tool_failed", "message": type(e).__name__})
            known.update(outcome.documents)
            yield AgentEvent("tool", {"step": step, "name": c.name, "args": c.arguments, "status": outcome.status,
                                      "result": outcome.result, "duration_ms": (clock() - t_tool) * 1000})
            messages.append({"role": "tool", "tool_call_id": c.id,
                             "content": json.dumps(outcome.result, ensure_ascii=False)})
    yield final("failed", "limit_steps", last_text)
