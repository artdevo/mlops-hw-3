"""HTTP-клиент к учебному доменному сервису.

Токен пользователя пересылается как есть. Ограниченные повторы (сетевые ошибки, 429, 5xx) с общим дедлайном.
Повторять запись безопасно только потому, что POST /tickets всегда идёт с Idempotency-Key: потерянный ответ
(обрыв соединения) приводит к повтору с тем же ключом и тому же ticket_id.
4xx (кроме 429) не повторяются: это осмысленный ответ сервиса.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import httpx


class DomainUnavailable(Exception):
    """Сервис недоступен после повторов (сеть, 5xx, дедлайн)."""


@dataclass
class DomainResponse:
    status: int
    body: Any
    attempts: int = 1
    replay: bool = False


class DomainClient:
    def __init__(self, base_url: str, *, timeout: float = 5.0, retries: int = 2, backoff: float = 0.2):
        self.base_url = base_url.rstrip("/")
        self.timeout, self.retries, self.backoff = timeout, retries, backoff
        self._http = httpx.AsyncClient(base_url=self.base_url)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def request(self, method: str, path: str, *, token: str, ns: str = "prod", json: Any = None,
                      idempotency_key: str | None = None, deadline: float | None = None) -> DomainResponse:
        """deadline — абсолютное время time.monotonic(), после которого повторы не делаются."""
        headers = {"Authorization": f"Bearer {token}"}
        if ns != "prod":
            headers["X-Test-Namespace"] = ns       # сервис учитывает его только при TEST_MODE=1
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if method.upper() == "POST" and not idempotency_key:
            raise ValueError("POST без Idempotency-Key повторять небезопасно")
        last = "unknown"
        for attempt in range(1, self.retries + 2):
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise DomainUnavailable(f"deadline exceeded ({last})")
            per_try = self.timeout if remaining is None else min(self.timeout, remaining)
            try:
                r = await self._http.request(method, path, headers=headers, json=json, timeout=per_try)
            except httpx.TransportError as e:       # включает обрыв ответа: RemoteProtocolError, ReadError, таймауты
                last = type(e).__name__
            else:
                if r.status_code == 429 or r.status_code >= 500:
                    last = f"HTTP {r.status_code}"
                else:
                    try:
                        body = r.json()
                    except ValueError:
                        body = {"error": "invalid_json"}
                    return DomainResponse(r.status_code, body, attempt, r.headers.get("Idempotent-Replay") == "true")
            if attempt <= self.retries:
                await asyncio.sleep(min(self.backoff * 2 ** (attempt - 1), 2.0))
        raise DomainUnavailable(f"{last} after {self.retries + 1} attempts")

    async def admin(self, method: str, path: str, ns: str, json: Any = None) -> tuple[int, Any]:
        """Служебные вызовы /_test/* (только TEST_MODE): без токена пользователя."""
        r = await self._http.request(method, path, headers={"X-Test-Namespace": ns}, json=json, timeout=self.timeout)
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, None

    # удобные обёртки
    async def whoami(self, token: str, ns: str = "prod", **kw):
        return await self.request("GET", "/whoami", token=token, ns=ns, **kw)

    async def account(self, token: str, ns: str = "prod", **kw):
        return await self.request("GET", "/account", token=token, ns=ns, **kw)

    async def service_status(self, token: str, service_id: str, ns: str = "prod", **kw):
        return await self.request("GET", f"/services/{service_id}/status", token=token, ns=ns, **kw)

    async def ticket(self, token: str, ticket_id: str, ns: str = "prod", **kw):
        return await self.request("GET", f"/tickets/{ticket_id}", token=token, ns=ns, **kw)

    async def create_ticket(self, token: str, payload: dict, idempotency_key: str, ns: str = "prod", **kw):
        return await self.request("POST", "/tickets", token=token, ns=ns, json=payload,
                                  idempotency_key=idempotency_key, **kw)
