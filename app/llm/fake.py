"""Имитатор LLM для make test: сценарные ответы и инжекция сбоев (429, 5xx, таймаут, обрыв потока). Без сети и ключей."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from .base import LLMEvent, LLMRequest, ToolCall


@dataclass
class Turn:
    text: str = ""
    tool_calls: list[tuple[str, str]] = field(default_factory=list)   # (имя, сырой JSON аргументов)
    error: Exception | None = None
    error_after_text: bool = False        # True: сначала отдать текст, потом оборвать поток
    usage: tuple[int, int] | None = (10, 5)
    delay: float = 0.0                    # пауза между фрагментами (для проверки дедлайна и отмены)
    chunk_size: int = 6


class FakeProvider:
    def __init__(self, turns: list[Turn]):
        self.turns = list(turns)
        self.requests: list[LLMRequest] = []
        self.closed = 0                   # сколько потоков закрыто досрочно (отмена потребителем)

    async def stream(self, req: LLMRequest) -> AsyncIterator[LLMEvent]:
        self.requests.append(req)
        if not self.turns:
            raise AssertionError("FakeProvider: сценарий закончился, а модель вызвана снова")
        turn = self.turns.pop(0)
        completed = False
        try:
            if turn.error and not turn.error_after_text:
                raise turn.error
            for i in range(0, len(turn.text), turn.chunk_size):
                if turn.delay:
                    await asyncio.sleep(turn.delay)
                yield LLMEvent(kind="text_delta", text=turn.text[i:i + turn.chunk_size])
            if turn.error:
                raise turn.error
            for n, (name, args) in enumerate(turn.tool_calls):
                yield LLMEvent(kind="tool_call", tool_call=ToolCall(f"call_{len(self.requests)}_{n}", name, args))
            if turn.usage:
                yield LLMEvent(kind="usage", input_tokens=turn.usage[0], output_tokens=turn.usage[1])
            yield LLMEvent(kind="done")
            completed = True
        finally:
            if not completed:
                self.closed += 1
