"""Предложения обращений и их подтверждение.

GET  /v1/proposals/latest?session=s1       последнее предложение диалога
POST /v1/proposals/{id}/confirm            заголовок Idempotency-Key обязателен; тело (необязательно): {"content_hash": "..."}

Подтверждение — команда пользователя через API, а не текст модели. Оно привязано к пользователю, id и хэшу содержимого.
Запись во внешний сервис идёт внутри транзакции со строкой предложения (FOR UPDATE), поэтому параллельные подтверждения не
создадут дубль. Во внешний сервис уходит стабильный ключ `proposal-<id>`: потерянный ответ и повтор после сбоя возвращают то же
обращение. 201 создано, 200 повтор, 409 конфликт (superseded, already_confirmed, conflict_key, hash_mismatch), 503 сервис недоступен.
"""
from __future__ import annotations

import re
import time
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from .. import store
from ..auth import Identity, get_identity
from ..domain_client import DomainUnavailable
from ..policy import decide_confirm

router = APIRouter()
KEY_RE = re.compile(store.IDEM_KEY_RE)


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content_hash: str | None = None


@router.get("/v1/proposals/latest")
async def latest(session: str, request: Request, who: Identity = Depends(get_identity)):
    p = await store.latest_proposal(request.app.state.pool, who.ns, who.user_id, session)
    if p is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return p


@router.post("/v1/proposals/{proposal_id}/confirm")
async def confirm(proposal_id: uuid.UUID, request: Request, body: ConfirmIn | None = None,
                  idempotency_key: str | None = Header(default=None), who: Identity = Depends(get_identity)):
    if not idempotency_key or not KEY_RE.match(idempotency_key):
        return JSONResponse({"error": "idempotency_key_required"}, status_code=422)
    s = request.app.state
    async with s.pool.connection() as conn:
        async with conn.transaction():
            proposal = await store.get_proposal_for_update(conn, who.ns, who.user_id, proposal_id)
            if proposal is None:
                return JSONResponse({"error": "not_found"}, status_code=404)
            existing = await store.get_confirmation(conn, who.ns, who.user_id, idempotency_key)
            decision = decide_confirm(proposal, existing, body.content_hash if body else None)
            if decision == "replay":
                return JSONResponse({"replay": True, "proposal_id": str(proposal["id"]), "ticket_id": existing["ticket_id"]})
            if decision != "do_confirm":
                return JSONResponse({"error": decision, "proposal_id": str(proposal["id"]), "ticket_id": proposal["ticket_id"]},
                                    status_code=409)
            try:
                resp = await s.domain.create_ticket(
                    who.token, dict(proposal["content"]), idempotency_key=f"proposal-{proposal['id']}", ns=who.ns,
                    deadline=time.monotonic() + s.config.limits.request_deadline_s)
            except DomainUnavailable:
                raise HTTPException(503, {"error": "service_unavailable", "retryable": True}) from None   # откат: предложение остаётся pending
            if resp.status not in (200, 201):
                raise HTTPException(422, {"error": "rejected_by_service", "status": resp.status})
            ticket = resp.body
            await store.record_confirmation(conn, who.ns, who.user_id, idempotency_key, proposal, ticket["ticket_id"])
    return JSONResponse({"replay": False, "proposal_id": str(proposal["id"]), "ticket_id": ticket["ticket_id"],
                         "ticket": ticket}, status_code=201)
