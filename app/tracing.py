"""Трассировка: OpenTelemetry -> Jaeger (OTLP) + полная запись в Postgres (app.llm_calls / tool_calls / trace_events).

Один trace_id = один пользовательский запрос: он РАВЕН request_id (uuid как 128-бит), поэтому трассу в Jaeger можно искать по
идентификатору запроса. Спан `chat.request` объединяет этапы: подготовка (история, память, поиск), каждый вызов LLM, инструменты,
первый фрагмент ответа и фиксация результата. Секреты и токены в атрибуты не попадают; безопасный снимок контекста модели хранится в
app.llm_calls.context_snapshot (в Jaeger он не отправляется: большой объём).
Сбой трассировки никогда не влияет на запрос: экспорт обёрнут в try/except и выполняется после фиксации результата.
"""
from __future__ import annotations

import contextvars
import json
import logging
import random
import uuid
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("nimbusdesk.tracing")
_trace_id: contextvars.ContextVar[int] = contextvars.ContextVar("nimbus_trace_id", default=0)
_SECRET_EXACT = {"token", "authorization", "api_key", "apikey", "password", "secret", "bearer", "cookie"}
_SECRET_SUFFIX = ("_token", "_secret", "_password", "_api_key", ".token", ".password")   # input_tokens/output_tokens — это счётчики, не секреты


def _is_secret(key: str) -> bool:
    k = key.lower()
    return k in _SECRET_EXACT or k.endswith(_SECRET_SUFFIX) or "authorization" in k


@dataclass
class Span:
    name: str
    start: float                      # секунды (time.time())
    end: float
    attrs: dict[str, Any] = field(default_factory=dict)
    parent: int | None = None         # индекс родителя в списке


def clean_attrs(attrs: dict[str, Any]) -> dict[str, Any]:
    """Только примитивы; None пропускается; секретные ключи удаляются; длинные строки обрезаются."""
    out: dict[str, Any] = {}
    for k, v in attrs.items():
        if v is None or _is_secret(k):
            continue
        if isinstance(v, (bool, int, float)):
            out[k] = v
        elif isinstance(v, str):
            out[k] = v if len(v) <= 500 else v[:500] + "…"
        else:
            s = json.dumps(v, ensure_ascii=False, default=str)
            out[k] = s if len(s) <= 500 else s[:500] + "…"
    return out


def build_spans(*, t_start: float, t_end: float, root_attrs: dict[str, Any], stages: list[dict[str, Any]]) -> list[Span]:
    """Корневой спан запроса + дочерние этапы в порядке начала. Этапы обрезаются границами запроса."""
    t_end = max(t_end, t_start)
    spans = [Span("chat.request", t_start, t_end, clean_attrs(root_attrs), None)]
    for st in sorted(stages, key=lambda s: s["start"]):
        start = min(max(st["start"], t_start), t_end)
        end = min(max(st["end"], start), t_end)
        spans.append(Span(st["name"], start, end, clean_attrs(st.get("attrs", {})), 0))
    return spans


class OtelExporter:
    def __init__(self, endpoint: str):
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.id_generator import IdGenerator

        class RequestIdGenerator(IdGenerator):
            def generate_span_id(self) -> int:
                return random.getrandbits(64) or 1

            def generate_trace_id(self) -> int:
                return _trace_id.get() or random.getrandbits(128)

        self._trace = trace
        self._provider = TracerProvider(resource=Resource.create({"service.name": "nimbusdesk-agent"}),
                                        id_generator=RequestIdGenerator())
        self._provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=True)))
        self._tracer = self._provider.get_tracer("nimbusdesk")

    def export(self, request_id: uuid.UUID, spans: list[Span]) -> None:
        if not spans:
            return
        token = _trace_id.set(request_id.int)
        try:
            root = self._tracer.start_span(spans[0].name, context=self._trace.set_span_in_context(self._trace.INVALID_SPAN),
                                           start_time=int(spans[0].start * 1e9), attributes=spans[0].attrs)
            ctx = self._trace.set_span_in_context(root)
            for sp in spans[1:]:
                child = self._tracer.start_span(sp.name, context=ctx, start_time=int(sp.start * 1e9), attributes=sp.attrs)
                child.end(end_time=int(sp.end * 1e9))
            root.end(end_time=int(spans[0].end * 1e9))
        finally:
            _trace_id.reset(token)

    def shutdown(self) -> None:
        self._provider.shutdown()


def make_exporter(endpoint: str) -> OtelExporter | None:
    """None, если трассировка отключена (нет адреса) или библиотеки недоступны: сервис работает без Jaeger."""
    if not endpoint:
        return None
    try:
        return OtelExporter(endpoint)
    except Exception as e:  # noqa: BLE001
        log.warning("OpenTelemetry disabled: %s: %s", type(e).__name__, e)
        return None
