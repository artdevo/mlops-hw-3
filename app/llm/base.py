"""Интерфейс LLM-провайдера. Реализации: openai_compat (настоящая) и fake (имитатор для тестов).

Правила допуска инструментов, бюджеты и права пользователя не зависят от провайдера:
они реализованы в app/agent и app/tools, а провайдер только возвращает события.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str          # сырой JSON от модели; валидируется ДО исполнения


@dataclass
class LLMEvent:
    kind: str               # text_delta | tool_call | usage | done
    text: str = ""
    tool_call: ToolCall | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None


@dataclass
class LLMRequest:
    model: str
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] = field(default_factory=list)
    temperature: float = 0.0
    max_tokens: int = 600
    timeout_s: float = 30.0


class LLMProvider(Protocol):
    def stream(self, req: LLMRequest) -> AsyncIterator[LLMEvent]:
        """Потоковый вызов. Ошибки: LLMRateLimited, LLMServerError, LLMTimeout (см. app/llm/errors.py)."""
        ...
