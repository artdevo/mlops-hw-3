"""Клиент OpenAI-совместимого API: стриминг, tool calls, usage. ОДНА попытка на вызов: повторы, дедлайн и бюджеты — в цикле агента.

Проверено make llm-smoke на выданной модели: стрим, usage в потоке, штатный tool calling (в т.ч. потоковый).
События: text_delta (по мере прихода), tool_call (после сборки аргументов, в конце потока), usage, done.
Ключ и заголовки авторизации не попадают ни в исключения, ни в логи.
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx

from .base import LLMEvent, LLMRequest, ToolCall
from .errors import LLMBadRequest, LLMRateLimited, LLMServerError, LLMTimeout


def _map_http_error(status: int, headers, body: bytes):
    snippet = body[:200].decode("utf-8", "replace")
    if status == 429:
        try:
            ra = float(headers.get("retry-after"))
        except (TypeError, ValueError):
            ra = None
        return LLMRateLimited(ra)
    if status >= 500 or status == 408:
        return LLMServerError(f"HTTP {status}")
    return LLMBadRequest(f"HTTP {status}: {snippet}")


class OpenAICompatProvider:
    def __init__(self, base_url: str, api_key: str, client: httpx.AsyncClient | None = None):
        self.base_url = base_url.rstrip("/")
        self._key = api_key
        self._http = client or httpx.AsyncClient()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def stream(self, req: LLMRequest) -> AsyncIterator[LLMEvent]:
        payload: dict = {"model": req.model, "messages": req.messages, "temperature": req.temperature,
                         "max_tokens": req.max_tokens, "stream": True, "stream_options": {"include_usage": True}}
        if req.tools:
            payload["tools"] = req.tools
            payload["tool_choice"] = "auto"
        slots: dict[int, dict] = {}
        usage: dict | None = None
        try:
            async with self._http.stream(
                    "POST", f"{self.base_url}/chat/completions", json=payload,
                    headers={"Authorization": f"Bearer {self._key}"},
                    timeout=httpx.Timeout(req.timeout_s, connect=min(req.timeout_s, 10.0))) as r:
                if r.status_code >= 400:
                    raise _map_http_error(r.status_code, r.headers, await r.aread())
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    ev = json.loads(data)
                    if ev.get("usage"):
                        usage = ev["usage"]
                    for ch in ev.get("choices") or []:
                        delta = ch.get("delta") or {}
                        if delta.get("content"):
                            yield LLMEvent(kind="text_delta", text=delta["content"])
                        for tc in delta.get("tool_calls") or []:
                            slot = slots.setdefault(tc.get("index", 0), {"id": "", "name": "", "arguments": ""})
                            slot["id"] = tc.get("id") or slot["id"]
                            fn = tc.get("function") or {}
                            slot["name"] += fn.get("name") or ""
                            slot["arguments"] += fn.get("arguments") or ""
        except httpx.TimeoutException as e:
            raise LLMTimeout(type(e).__name__) from None
        except httpx.TransportError as e:               # обрыв соединения, DNS и т.п.
            raise LLMServerError(type(e).__name__) from None

        for n, idx in enumerate(sorted(slots)):
            s = slots[idx]
            yield LLMEvent(kind="tool_call",
                           tool_call=ToolCall(s["id"] or f"call_{idx}_{n}", s["name"], s["arguments"] or "{}"))
        if usage:
            yield LLMEvent(kind="usage", input_tokens=usage.get("prompt_tokens"),
                           output_tokens=usage.get("completion_tokens"))
        yield LLMEvent(kind="done")
