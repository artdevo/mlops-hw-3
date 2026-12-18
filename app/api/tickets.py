"""GET /v1/tickets/{id}: пользователь читает СВОЁ обращение, оператор — обращения своей организации; чужая организация недоступна.
Права проверяет доменный сервис по токену пользователя (организация и роль определяются сервером). «Нет доступа» и «не существует» дают
одинаковый ответ 404. Тот же путь использует инструмент get_ticket."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from ..auth import Identity, get_identity
from ..domain_client import DomainUnavailable

router = APIRouter()


@router.get("/v1/tickets/{ticket_id}")
async def read_ticket(ticket_id: str, request: Request, who: Identity = Depends(get_identity)):
    try:
        resp = await request.app.state.domain.ticket(who.token, ticket_id, ns=who.ns)
    except DomainUnavailable:
        return JSONResponse({"error": "service_unavailable"}, status_code=503)
    if resp.status == 200:
        return resp.body
    if resp.status == 404:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return JSONResponse({"error": "rejected", "status": resp.status}, status_code=422)
