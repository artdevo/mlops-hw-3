"""Память пользователя: POST /v1/memory (создать или заменить по ключу), PUT /v1/memory/{key}, DELETE /v1/memory/{key}, GET /v1/memory.
Только свои факты (владелец — аутентифицированный пользователь). Ответ содержит indexed/index_updated: сообщает, дошла ли операция до
векторного индекса; источник истины — Postgres, индекс восстанавливается командой `make reindex-memory`."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..auth import Identity, get_identity
from ..memory import store as memory

router = APIRouter()


class RememberIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=500)


class ValueIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str = Field(min_length=1, max_length=500)


@router.post("/v1/memory")
async def remember(body: RememberIn, request: Request, who: Identity = Depends(get_identity)):
    s = request.app.state
    fact, created, indexed = await memory.remember(s.pool, s.qdrant, s.embedder, who.ns, who.user_id, body.key, body.value)
    return JSONResponse({**fact, "created": created, "indexed": indexed}, status_code=201 if created else 200)


@router.put("/v1/memory/{key}")
async def update(key: str, body: ValueIn, request: Request, who: Identity = Depends(get_identity)):
    s = request.app.state
    try:
        fact, indexed = await memory.update(s.pool, s.qdrant, s.embedder, who.ns, who.user_id, key, body.value)
    except memory.MemoryNotFound:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return {**fact, "indexed": indexed}


@router.delete("/v1/memory/{key}")
async def delete(key: str, request: Request, who: Identity = Depends(get_identity)):
    s = request.app.state
    try:
        index_updated = await memory.delete(s.pool, s.qdrant, who.ns, who.user_id, key)
    except memory.MemoryNotFound:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return {"deleted": True, "key": key, "index_updated": index_updated}


@router.get("/v1/memory")
async def list_memory(request: Request, who: Identity = Depends(get_identity)):
    return {"facts": await memory.list_live(request.app.state.pool, who.ns, who.user_id)}
