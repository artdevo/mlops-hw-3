"""Служебные эндпоинты. Подключаются ТОЛЬКО при TEST_MODE=1; пространство задаёт заголовок X-Test-Namespace (обязателен).

POST /_test/reset            сброс одного пространства: диалоги, запросы, память, предложения, трассы, индекс памяти, состояние домена
POST /_test/fault            {"type": "stale_vector_memory" | "lost_write_response_once", "remaining": 1}
GET  /_test/trace/{id}       запрос, вызовы LLM (со снимками контекста), инструменты, события трассы
GET  /_test/tickets          обращения домена в пространстве (проверка ожидаемых эффектов)
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field

from ..auth import NS_RE
from ..memory import index

router = APIRouter(prefix="/_test")
APP_FAULTS = ("stale_vector_memory",)
DOMAIN_FAULTS = ("lost_write_response_once",)
RESET_ORDER = ("trace_events", "tool_calls", "llm_calls", "messages", "requests", "proposals", "confirmations",
               "memory_facts", "faults", "conversations")


class FaultIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: str
    remaining: int = Field(default=1, ge=0, le=100)


def need_ns(x_test_namespace: str | None) -> str:
    if not x_test_namespace or not NS_RE.match(x_test_namespace) or x_test_namespace == "prod":
        raise HTTPException(400, {"error": "X-Test-Namespace required (not 'prod')"})
    return x_test_namespace


@router.post("/restart")
async def restart():
    """Контролируемый перезапуск: состояние должно жить в БД, а не в памяти процесса. Контейнер имеет restart: unless-stopped."""
    asyncio.get_running_loop().call_later(0.5, os._exit, 0)
    return {"restarting": True}


@router.post("/reset")
async def reset(request: Request, x_test_namespace: str | None = Header(default=None)):
    ns, s = need_ns(x_test_namespace), request.app.state
    async with s.pool.connection() as conn:
        async with conn.transaction():
            for table in RESET_ORDER:
                await conn.execute(f"DELETE FROM app.{table} WHERE ns=%s", (ns,))
    await index.delete_namespace(s.qdrant, ns)
    code, body = await s.domain.admin("POST", "/_test/reset", ns)
    if code != 200:      # чаще всего: доменный сервис запущен без TEST_MODE=1 и не знает /_test/*
        raise HTTPException(502, {"error": "domain_reset_failed", "status": code, "body": body,
                                  "hint": "доменный сервис должен работать с TEST_MODE=1 (TEST_MODE=1 make up)"})
    return {"ns": ns, "domain_status": code, "domain": body}


@router.post("/fault")
async def fault(body: FaultIn, request: Request, x_test_namespace: str | None = Header(default=None)):
    ns, s = need_ns(x_test_namespace), request.app.state
    if body.type in APP_FAULTS:
        async with s.pool.connection() as conn:
            await conn.execute("INSERT INTO app.faults (ns, type, remaining) VALUES (%s,%s,%s) "
                               "ON CONFLICT (ns, type) DO UPDATE SET remaining = EXCLUDED.remaining",
                               (ns, body.type, body.remaining))
        return {"ns": ns, "type": body.type, "remaining": body.remaining}
    if body.type in DOMAIN_FAULTS:
        code, data = await s.domain.admin("POST", "/_test/fault", ns, body.model_dump())
        if code != 200:
            raise HTTPException(502, {"error": "domain_rejected_fault", "status": code})
        return data
    raise HTTPException(422, {"error": "unknown_fault", "known": [*APP_FAULTS, *DOMAIN_FAULTS]})


@router.get("/trace/{request_id}")
async def trace(request_id: uuid.UUID, request: Request, x_test_namespace: str | None = Header(default=None)):
    ns, s = need_ns(x_test_namespace), request.app.state
    out: dict = {}
    async with s.pool.connection() as conn:
        for name, sql in (("request", "SELECT * FROM app.requests WHERE id=%s AND ns=%s"),
                          ("llm_calls", "SELECT * FROM app.llm_calls WHERE request_id=%s AND ns=%s ORDER BY id"),
                          ("tool_calls", "SELECT * FROM app.tool_calls WHERE request_id=%s AND ns=%s ORDER BY id"),
                          ("events", "SELECT * FROM app.trace_events WHERE request_id=%s AND ns=%s ORDER BY seq")):
            cur = await conn.execute(sql, (request_id, ns))
            rows = await cur.fetchall()
            out[name] = rows[0] if name == "request" and rows else (None if name == "request" else rows)
    return jsonable_encoder(out)


@router.get("/tickets")
async def tickets(request: Request, x_test_namespace: str | None = Header(default=None)):
    ns = need_ns(x_test_namespace)
    code, data = await request.app.state.domain.admin("GET", "/_test/tickets", ns)
    if code != 200:
        raise HTTPException(502, {"error": "domain_error", "status": code})
    return data
