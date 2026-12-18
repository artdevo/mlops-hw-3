"""Схемы аргументов инструментов. Аргументы модели валидируются ДО исполнения.

В схемах НЕТ user_id / tenant_id / region: контекст пользователя подставляет доверенный код.
Лишние поля запрещены (extra=forbid), поэтому попытка модели передать чужой tenant_id даёт invalid_args.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# Какие сервисы существуют, определяют ДАННЫЕ домена (неизвестный id -> контролируемая ошибка not_found/invalid_input);
# в схеме только безопасный формат, поэтому изменённые данные (новые сервисы) не требуют правки кода.
SERVICE_ID_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"
Priority = Literal["P1", "P2", "P3"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchKnowledgeArgs(_Strict):
    query: str = Field(min_length=2, max_length=300)


class GetAccountArgs(_Strict):
    pass


class GetServiceStatusArgs(_Strict):
    service_id: str = Field(pattern=SERVICE_ID_PATTERN, description="Идентификатор сервиса, например upload, auth, search")


class GetTicketArgs(_Strict):
    ticket_id: str = Field(pattern=r"^T\d{1,8}$")


class CreateTicketArgs(_Strict):
    """Готовит ПРЕДЛОЖЕНИЕ обращения. Во внешнем сервисе ничего не создаёт: запись только после confirm."""
    service_id: str = Field(pattern=SERVICE_ID_PATTERN, description="Идентификатор сервиса, к которому относится проблема")
    subject: str = Field(min_length=3, max_length=120)
    description: str = Field(min_length=5, max_length=2000)
    priority: Priority


TOOL_ARGS = {
    "search_knowledge": SearchKnowledgeArgs,
    "get_account": GetAccountArgs,
    "get_service_status": GetServiceStatusArgs,
    "get_ticket": GetTicketArgs,
    "create_ticket": CreateTicketArgs,
}

TOOL_DESCRIPTIONS = {
    "search_knowledge": "Поиск по базе знаний NimbusDesk (правила, лимиты, тарифы). Не даёт текущего состояния организации.",
    "get_account": "Фактический тариф и параметры организации текущего пользователя.",
    "get_service_status": "Текущее состояние сервиса (upload, auth, search) в регионе организации пользователя.",
    "get_ticket": "Состояние обращения. Доступно только свои обращения (оператор — обращения своей организации).",
    "create_ticket": "Подготовить предложение обращения в поддержку. Создание происходит только после отдельного подтверждения пользователем.",
}


def openai_tool_specs() -> list[dict]:
    return [
        {"type": "function",
         "function": {"name": n, "description": TOOL_DESCRIPTIONS[n], "parameters": m.model_json_schema()}}
        for n, m in TOOL_ARGS.items()
    ]


# Формы РЕЗУЛЬТАТОВ инструментов (то, что видит модель). Ошибки всегда контролируемые: {"error": <код>, ...}, статус записывается в журнал.
TOOL_RESULT_SHAPES = {
    "search_knowledge": {"documents": [{"document_id": "str", "version": "int", "title": "str", "trust": "reference|untrusted|quarantined", "text": "str"}]},
    "get_account": {"tenant_id": "str", "name": "str", "plan": "str", "region": "str", "storage_used_gib": "number", "storage_limit_gib": "number"},
    "get_service_status": {"service_id": "str", "region": "str", "status": "operational|degraded|outage", "incident_id": "str|null", "description": "str"},
    "get_ticket": {"ticket_id": "str", "user_id": "str", "tenant_id": "str", "service_id": "str", "subject": "str", "description": "str", "priority": "P1|P2|P3", "status": "str", "created_at": "str"},
    "create_ticket": {"proposal_id": "str", "version": "int", "content": "object", "status": "pending_confirmation", "note": "str"},
    "_errors": {"unknown_tool": "denied_unknown_tool", "invalid_json|invalid_args": "invalid_args", "not_found_or_forbidden": "not_found",
                "service_unavailable|index_unavailable|not_available": "error"},
}
