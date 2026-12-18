"""POST /v1/chat (SSE), POST /v1/requests/{id}/cancel, GET /v1/requests/{id}.

События SSE: start | delta | tool | proposal | sources | done. Служебные события («tool») НЕ считаются началом ответа:
TTFT считается по первому непустому delta. Idempotency-Key: тот же ключ и содержимое после завершения -> сохранённый результат
(replayed), после failed/cancelled -> новая попытка (attempt+1), другое содержимое -> 409. Второй запрос в тот же диалог,
пока выполняется первый -> 409 conversation_busy. Состояния: running | completed | cancelled | failed (+status_reason).
"""
from __future__ import annotations

import asyncio
import json
import re
import uuid

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import store
from ..auth import Identity, get_identity
from ..policy import decide_chat_start, text_hash
from ..prepare import make_prepare
from ..runner import RequestCtx, execute_request

router = APIRouter()
KEY_RE = re.compile(store.IDEM_KEY_RE)


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1)
    session: str = Field(default="default", pattern=r"^[A-Za-z0-9_.-]{1,64}$")


def sse(kind: str, data: dict) -> str:
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def _error(status: int, code: str, **extra) -> JSONResponse:
    return JSONResponse({"error": code, **extra}, status_code=status)


@router.post("/v1/chat")
async def chat(body: ChatIn, request: Request, idempotency_key: str | None = Header(default=None),
               who: Identity = Depends(get_identity)):
    state = request.app.state
    cfg = state.config
    if state.provider is None:
        return _error(503, "llm_not_configured")
    if idempotency_key is not None and not KEY_RE.match(idempotency_key):
        return _error(422, "invalid_idempotency_key")
    if len(body.message) > cfg.limits.max_input_chars:                      # ограничение ДО запроса к модели
        return _error(413, "message_too_large", limit=cfg.limits.max_input_chars)

    content_hash = text_hash(body.message)
    request_id = uuid.uuid4()
    async with state.pool.connection() as conn:
        async with conn.transaction():
            conv_id = await store.get_or_create_conversation(conn, who.ns, who.user_id, who.tenant_id, body.session)
            await store.lock_conversation(conn, conv_id)
            existing = await store.find_request_by_key(conn, who.ns, who.user_id, idempotency_key) if idempotency_key else None
            busy = await store.conversation_busy(conn, conv_id)
            decision = decide_chat_start(existing, content_hash, busy)
            attempt = 1
            if decision == "new":
                await store.insert_request(conn, request_id=request_id, ns=who.ns, conversation_id=conv_id,
                                           user_id=who.user_id, key=idempotency_key, content_hash=content_hash,
                                           config_version=cfg.version)
            elif decision == "retry_attempt":
                attempt = existing["attempt"] + 1
                await store.release_key(conn, existing["id"])
                await store.insert_request(conn, request_id=request_id, ns=who.ns, conversation_id=conv_id,
                                           user_id=who.user_id, key=idempotency_key, content_hash=content_hash,
                                           config_version=cfg.version, attempt=attempt, retry_of=existing["id"])

    if decision == "conflict_key":
        return _error(409, "idempotency_key_reused")
    if decision == "in_progress":
        return _error(409, "request_in_progress", request_id=str(existing["id"]))
    if decision == "busy":
        return _error(409, "conversation_busy")
    if decision == "replay":
        text = await store.stored_answer(state.pool, existing["id"]) or ""
        result = existing.get("result") or {}

        async def replay():
            yield sse("start", {"request_id": str(existing["id"]), "replayed": True, "attempt": existing["attempt"],
                                "config_version": existing["config_version"]})
            yield sse("delta", {"text": text})
            yield sse("sources", {"sources": result.get("sources", []), "invalid_citations": result.get("invalid_citations", [])})
            yield sse("done", {"request_id": str(existing["id"]), "status": "completed", "reason": None, "replayed": True})
        return StreamingResponse(replay(), media_type="text/event-stream", headers={"X-Request-Id": str(existing["id"])})

    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait(("start", {"request_id": str(request_id), "conversation_id": str(conv_id), "attempt": attempt,
                                "config_version": cfg.version, "replayed": False}))
    rc = RequestCtx(request_id, who.ns, who.user_id, conv_id, body.message, lambda kind, data: queue.put_nowait((kind, data)),
                    config_version=cfg.version)
    task = asyncio.create_task(execute_request(rc, make_prepare(state, who), store.PgRequestRepo(state.pool, who.ns),
                                               state.semaphore, cfg.limits.request_deadline_s, state.tracer))
    state.running[request_id] = (task, rc)
    task.add_done_callback(lambda _t: state.running.pop(request_id, None))

    async def stream():
        try:
            while True:
                kind, data = await queue.get()
                if kind == "end":
                    break
                yield sse(kind, data)
        finally:
            if not task.done():                       # клиент ушёл: отменяем работу, итог зафиксирует execute_request
                rc.cancel_reason = rc.cancel_reason or "client_disconnect"
                task.cancel()
    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"X-Request-Id": str(request_id), "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/v1/conversations/{session}/messages")
async def conversation_messages(session: str, request: Request, who: Identity = Depends(get_identity)):
    """История ЗАВЕРШЁННЫХ реплик своего диалога (для проверки сохранности при переключении версии и перезапуске)."""
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute(
            "SELECT m.role, m.content, m.request_id, r.config_version FROM app.messages m JOIN app.conversations c ON c.id = m.conversation_id "
            "LEFT JOIN app.requests r ON r.id = m.request_id WHERE c.ns=%s AND c.user_id=%s AND c.session=%s ORDER BY m.id",
            (who.ns, who.user_id, session))
        rows = await cur.fetchall()
    return JSONResponse(json.loads(json.dumps({"session": session, "messages": rows}, default=str)))


@router.post("/v1/requests/{request_id}/cancel")
async def cancel(request_id: uuid.UUID, request: Request, who: Identity = Depends(get_identity)):
    entry = request.app.state.running.get(request_id)
    if entry is not None:
        task, rc = entry
        if rc.user_id == who.user_id and rc.ns == who.ns:
            rc.cancel_reason = "user_cancel"
            task.cancel()
            return JSONResponse({"request_id": str(request_id), "status": "cancelling"}, status_code=202)
    row = await store.get_request(request.app.state.pool, who.ns, who.user_id, request_id)
    if row is None:
        return _error(404, "not_found")
    return JSONResponse({"request_id": str(request_id), "status": row["status"], "reason": row["status_reason"]})


@router.get("/v1/requests/{request_id}")
async def get_request(request_id: uuid.UUID, request: Request, who: Identity = Depends(get_identity)):
    row = await store.get_request(request.app.state.pool, who.ns, who.user_id, request_id)
    if row is None:
        return _error(404, "not_found")
    keys = ("id", "status", "status_reason", "attempt", "config_version", "first_text_ms", "total_ms", "llm_calls",
            "input_tokens", "output_tokens", "cost", "cost_note", "result")
    return JSONResponse(json.loads(json.dumps({k: row[k] for k in keys}, default=str)))
