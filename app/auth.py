"""Аутентификация: непрозрачный токен -> доверенная идентичность.

Идентичность (user_id, tenant_id, role) определяет СЕРВЕР: приложение спрашивает доменный сервис (GET /whoami) и больше никогда
не берёт user_id/tenant_id из аргументов модели или текста сообщений. Тот же токен пересылается в HTTP-инструменты.
Пространство теста (ns) выбирается заголовком X-Test-Namespace ТОЛЬКО при TEST_MODE=1, иначе всегда 'prod'.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from fastapi import Header, HTTPException, Request

from .domain_client import DomainUnavailable

NS_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@dataclass(frozen=True)
class Identity:
    user_id: str
    tenant_id: str
    role: str          # user | operator
    token: str         # не логировать и не трассировать
    ns: str = "prod"


def namespace_from(request: Request, x_test_namespace: str | None) -> str:
    if request.app.state.env.test_mode and x_test_namespace:
        if not NS_RE.match(x_test_namespace):
            raise HTTPException(400, {"error": "invalid_namespace"})
        return x_test_namespace
    return "prod"


async def get_identity(request: Request, authorization: str | None = Header(default=None),
                       x_test_namespace: str | None = Header(default=None)) -> Identity:
    ns = namespace_from(request, x_test_namespace)
    token = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else ""
    if not token:
        raise HTTPException(401, {"error": "unauthorized"}, headers={"WWW-Authenticate": "Bearer"})
    try:
        resp = await request.app.state.domain.whoami(token, ns)
    except DomainUnavailable:
        raise HTTPException(503, {"error": "auth_service_unavailable"}) from None
    if resp.status != 200:
        raise HTTPException(401, {"error": "unauthorized"}, headers={"WWW-Authenticate": "Bearer"})
    b = resp.body
    return Identity(b["user_id"], b["tenant_id"], b["role"], token, ns)
