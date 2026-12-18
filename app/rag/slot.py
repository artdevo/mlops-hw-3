"""Слот под документы организации: чистая логика слияния (ревизия 2: ДОБАВЛЕНИЕ без вытеснения).

Проблема baseline: запрос «по правилам НАШЕЙ организации» не содержит названия организации, а документ называется
«Правило организации Aurora»; плотный поиск по смыслу отдаёт общие документы, а документ организации остаётся за пределами top_k.
Слот гарантирует, что среди результатов есть хотя бы `slot` наиболее близких документов организации/оператора ТОЙ ЖЕ организации
(доступ проверяется так же строго, как в основном поиске).

Ревизия 1 (замена самого нижнего результата) на dev вытеснила нужный документ в dev-02 (он стоял 4-м из 4): один промах
сменился другим. Ревизия 2 ничего не вытесняет, поэтому результаты baseline сохраняются целиком (recall не может упасть).
Цена — до `slot` лишних документов в контексте.
"""
from __future__ import annotations

from typing import Any, Sequence

SCOPED = ("tenant", "operator")


def merge_slot(final: Sequence[Any], slot_hits: Sequence[Any], slot: int) -> tuple[list[Any], dict[str, list[str]]]:
    """Возвращает (итог, {applied}). Если среди результатов уже достаточно документов организации — ничего не меняет."""
    out = list(final)
    info: dict[str, list[str]] = {"applied": []}
    if slot <= 0:
        return out, info
    have = sum(1 for h in out if h.scope in SCOPED)
    for cand in slot_hits:
        if have >= slot:
            break
        if any(h.chunk_id == cand.chunk_id for h in out):
            continue
        out.append(cand)
        info["applied"].append(cand.chunk_id)
        have += 1
    return out, info
