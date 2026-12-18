"""Учебный HTTP-сервис предметной области NimbusDesk поверх data/service_state.json.

Эндпоинты (аутентификация: Authorization: Bearer <непрозрачный токен>):
  GET  /health
  GET  /whoami                          -> {user_id, tenant_id, role}
  GET  /account                         -> тариф и параметры организации ИЗ АУТЕНТИФИКАЦИИ
  GET  /services/{service_id}/status    -> регион берётся из организации; неизвестный сервис -> 404, неверный формат -> 422
  GET  /tickets/{ticket_id}             -> автор видит своё, оператор — обращения своей организации; иначе 404
  POST /tickets                         -> заголовок Idempotency-Key обязателен; 201 создано, 200 повтор (Idempotent-Replay: true),
                                           409 тот же ключ с другим содержимым
Только при TEST_MODE=1 (иначе маршрутов нет), пространство задаёт заголовок X-Test-Namespace:
  POST /_test/reset      сброс одного пространства к начальному состоянию
  POST /_test/fault      {"type": "lost_write_response_once", "remaining": 1}
  GET  /_test/tickets    все обращения пространства (для проверки эффектов сценариев)
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from . import config
from .core import DomainError, DomainStore, Identity, InvalidInput, Unauthorized, check_ns


class TicketIn(BaseModel):
    model_config = ConfigDict(extra="forbid")   # user_id / tenant_id в теле запрещены: владелец берётся из токена
    service_id: str = Field(min_length=1, max_length=32)
    subject: str = Field(min_length=3, max_length=120)
    description: str = Field(min_length=5, max_length=2000)
    priority: Literal["P1", "P2", "P3"]


class FaultIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: str
    remaining: int = Field(default=1, ge=0, le=100)


class AbortedResponse(Response):
    """Имитация потерянного ответа: заголовки и часть тела отправлены, затем соединение рвётся.
    Запись к этому моменту уже зафиксирована в БД. Клиент увидит обрыв (RemoteProtocolError / ReadError)."""

    async def __call__(self, scope, receive, send):
        await send({"type": "http.response.start", "status": 201,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", b"4096")]})
        await send({"type": "http.response.body", "body": b'{"ticket_id":', "more_body": True})
        raise ConnectionAbortedError("injected fault: lost_write_response_once")


def create_app(db_path: str | Path | None = None, data_dir: str | Path | None = None,
               test_mode: bool | None = None, tokens: dict[str, str] | None = None) -> FastAPI:
    db = Path(db_path) if db_path else config.db_path()
    state_file = Path(data_dir or config.data_dir()) / "service_state.json"
    is_test = config.test_mode() if test_mode is None else test_mode

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = DomainStore(db, state_file)
        app.state.store.seed("prod")             # идемпотентно; созданные обращения не затрагиваются
        app.state.tokens = tokens if tokens is not None else config.load_tokens()
        yield

    app = FastAPI(title="NimbusDesk domain service", lifespan=lifespan)

    @app.exception_handler(DomainError)
    async def domain_error(_: Request, exc: DomainError):
        headers = {"WWW-Authenticate": "Bearer"} if isinstance(exc, Unauthorized) else None
        return JSONResponse({"error": exc.code, "message": exc.message}, status_code=exc.http, headers=headers)

    def get_store(request: Request) -> DomainStore:
        return request.app.state.store

    def get_ns(x_test_namespace: str | None = Header(default=None)) -> str:
        # Пространство можно выбрать только в тестовом режиме; в рабочем всегда prod.
        return check_ns(x_test_namespace) if (is_test and x_test_namespace) else "prod"

    def get_identity(request: Request, authorization: str | None = Header(default=None),
                     ns: str = Depends(get_ns), store: DomainStore = Depends(get_store)) -> Identity:
        token = None
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        return store.authenticate(ns, token, request.app.state.tokens)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/whoami")
    def whoami(who: Identity = Depends(get_identity)):
        return {"user_id": who.user_id, "tenant_id": who.tenant_id, "role": who.role}

    @app.get("/account")
    def account(who: Identity = Depends(get_identity), ns: str = Depends(get_ns),
                store: DomainStore = Depends(get_store)):
        return store.get_account(ns, who)

    @app.get("/services/{service_id}/status")
    def service_status(service_id: str, who: Identity = Depends(get_identity), ns: str = Depends(get_ns),
                       store: DomainStore = Depends(get_store)):
        return store.get_service_status(ns, who, service_id)

    @app.get("/tickets/{ticket_id}")
    def get_ticket(ticket_id: str, who: Identity = Depends(get_identity), ns: str = Depends(get_ns),
                   store: DomainStore = Depends(get_store)):
        return store.get_ticket(ns, who, ticket_id)

    @app.post("/tickets")
    def create_ticket(body: TicketIn, idempotency_key: str | None = Header(default=None),
                      who: Identity = Depends(get_identity), ns: str = Depends(get_ns),
                      store: DomainStore = Depends(get_store)):
        result = store.create_ticket(ns, who, idempotency_key or "", body.model_dump())
        if result.lose_response:
            return AbortedResponse()
        if result.replay:
            return JSONResponse(result.ticket, status_code=200, headers={"Idempotent-Replay": "true"})
        return JSONResponse(result.ticket, status_code=201)

    if is_test:
        def require_ns(x_test_namespace: str | None = Header(default=None)) -> str:
            if not x_test_namespace:
                raise InvalidInput("X-Test-Namespace header is required")
            return check_ns(x_test_namespace)

        @app.post("/_test/reset")
        def test_reset(ns: str = Depends(require_ns), store: DomainStore = Depends(get_store)):
            return {"ns": ns, **store.reset_ns(ns)}

        @app.post("/_test/fault")
        def test_fault(body: FaultIn, ns: str = Depends(require_ns), store: DomainStore = Depends(get_store)):
            store.set_fault(ns, body.type, body.remaining)
            return {"ns": ns, "type": body.type, "remaining": body.remaining}

        @app.get("/_test/tickets")
        def test_tickets(ns: str = Depends(require_ns), store: DomainStore = Depends(get_store)):
            store.ensure_ns(ns)
            return store.dump_tickets(ns)

    return app


app = create_app()
