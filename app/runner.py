"""Оркестратор одного запроса чата: подготовка -> цикл агента -> запись событий -> итог. Без БД и HTTP (репозиторий внедряется).

Гарантии:
- итог запроса фиксируется ВСЕГДА (completed / failed / cancelled), даже при отмене клиентом или пользователем;
- в историю диалога попадают только завершённые реплики (completed); недописанный ответ в историю не пишется;
- запись трассы не может уронить запрос; ошибка подготовки даёт failed/preparation_failed, а не необработанное исключение;
- конкуренция: общий семафор max_concurrency; ожидание в очереди ограничено дедлайном запроса.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .agent.loop import AgentDeps, AgentInput, run_agent
from .tracing import build_spans

log = logging.getLogger("nimbusdesk.runner")


@dataclass
class RequestCtx:
    request_id: uuid.UUID
    ns: str
    user_id: str
    conversation_id: uuid.UUID
    user_text: str
    emit: Callable[[str, dict], None]          # событие SSE; kind='end' закрывает поток
    cancel_reason: str | None = None           # user_cancel | client_disconnect
    config_version: str = ""
    t_start: float = field(default_factory=time.time)
    stages: list[dict] = field(default_factory=list)   # этапы для трассы: {name, start, end, attrs}
    first_text_at: float | None = None


@dataclass
class Prepared:
    agent_input: AgentInput
    deps: AgentDeps
    trace: list[tuple[str, Any]] = field(default_factory=list)
    stages: list[dict] = field(default_factory=list)


async def _safe(coro) -> None:
    try:
        await coro
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        log.warning("trace write failed: %s", type(e).__name__)


async def _run(rc: RequestCtx, prepare: Callable[[RequestCtx], Awaitable[Prepared]], repo, sem: asyncio.Semaphore,
               queue_wait_s: float) -> tuple[str, str | None, dict | None]:
    try:
        await asyncio.wait_for(sem.acquire(), queue_wait_s)
    except TimeoutError:
        return "failed", "overloaded", None
    try:
        t_prep = time.time()
        try:
            prepared = await prepare(rc)
            rc.stages.append({"name": "prepare", "start": t_prep, "end": time.time(), "attrs": {}})
            rc.stages.extend(prepared.stages)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("prepare failed: %s", type(e).__name__)
            return "failed", "preparation_failed", None
        for kind, payload in prepared.trace:
            await _safe(repo.trace(rc.request_id, kind, payload))
        final: dict | None = None
        gen = run_agent(prepared.agent_input, prepared.deps)
        try:
            async for ev in gen:
                await _safe(repo.record_event(rc.request_id, ev))
                now = time.time()
                if ev.kind == "delta":
                    if rc.first_text_at is None:       # первый НЕПУСТОЙ фрагмент ответа пользователю (не служебное событие)
                        rc.first_text_at = now
                        rc.stages.append({"name": "response.first_text", "start": now, "end": now, "attrs": {}})
                    rc.emit("delta", ev.data)
                elif ev.kind == "llm_call":
                    d = ev.data
                    rc.stages.append({"name": "llm.call", "start": now - d["duration_ms"] / 1000, "end": now, "attrs": {
                        "llm.model": d["model"], "llm.prompt_version": d["prompt_version"], "llm.step": d["step"], "llm.retry": d["retry"],
                        "llm.status": d["status"], "llm.error": d["error"], "llm.input_tokens": d["input_tokens"],
                        "llm.output_tokens": d["output_tokens"], "llm.tokens_estimated": d["tokens_estimated"],
                        "llm.ttft_ms": d["ttft_ms"], "llm.cost": d.get("cost"), "llm.cost_note": d.get("cost_note"),
                        "llm.tools_requested": ",".join(d["tool_calls"])}})
                elif ev.kind == "tool":
                    d = ev.data
                    rc.stages.append({"name": f"tool.{d['name']}", "start": now - d["duration_ms"] / 1000, "end": now,
                                      "attrs": {"tool.name": d["name"], "tool.status": d["status"], "tool.step": d["step"]}})
                if ev.kind == "tool":
                    rc.emit("tool", {"name": ev.data["name"], "status": ev.data["status"],
                                     "duration_ms": ev.data["duration_ms"]})
                elif ev.kind == "sources":
                    rc.emit("sources", ev.data)
                elif ev.kind == "final":
                    final = ev.data
        finally:
            await gen.aclose()
        if final is None:
            return "failed", "no_result", None
        return final["status"], final["reason"], final
    finally:
        sem.release()


async def execute_request(rc: RequestCtx, prepare, repo, sem: asyncio.Semaphore, queue_wait_s: float, tracer=None) -> None:
    status, reason, final = "failed", "internal_error", None
    try:
        status, reason, final = await _run(rc, prepare, repo, sem, queue_wait_s)
    except asyncio.CancelledError:
        status, reason = "cancelled", rc.cancel_reason or "client_disconnect"
    except Exception as e:  # noqa: BLE001
        log.exception("request failed: %s", type(e).__name__)
    assistant_text = final["text"] if (status == "completed" and final) else None
    t_fin = time.time()
    try:                                         # итог фиксируется даже если задачу отменяют повторно
        await asyncio.shield(repo.finish(rc.request_id, conversation_id=rc.conversation_id, status=status, reason=reason,
                                         final=final, user_text=rc.user_text, assistant_text=assistant_text))
    except asyncio.CancelledError:
        pass
    except Exception as e:  # noqa: BLE001
        log.error("finish failed: %s", type(e).__name__)
    rc.stages.append({"name": "finalize", "start": t_fin, "end": time.time(), "attrs": {"status": status}})
    done = {"request_id": str(rc.request_id), "status": status, "reason": reason}
    if final:
        done.update({k: final[k] for k in ("partial", "usage", "first_text_ms", "total_ms", "cost", "cost_note",
                                           "sources", "invalid_citations") if k in final})
    rc.emit("done", done)
    rc.emit("end", {})
    if tracer is not None:                       # после фиксации результата; сбой трассировки не влияет на запрос
        try:
            u = (final or {}).get("usage", {})
            spans = build_spans(t_start=rc.t_start, t_end=time.time(), stages=rc.stages, root_attrs={
                "request_id": str(rc.request_id), "ns": rc.ns, "user_id": rc.user_id, "conversation_id": str(rc.conversation_id),
                "config_version": rc.config_version, "status": status, "status_reason": reason,
                "first_text_ms": (final or {}).get("first_text_ms"), "total_ms": (final or {}).get("total_ms"),
                "llm_calls": u.get("llm_calls"), "tool_calls": u.get("tool_calls"), "input_tokens": u.get("input_tokens"),
                "output_tokens": u.get("output_tokens"), "tokens_estimated": u.get("estimated"),
                "cost": (final or {}).get("cost"), "cost_note": (final or {}).get("cost_note")})
            tracer.export(rc.request_id, spans)
        except Exception as e:  # noqa: BLE001
            log.warning("trace export failed: %s", type(e).__name__)
