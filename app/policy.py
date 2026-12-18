"""Чистые решения API (без БД и сети): идемпотентность чата, подтверждение предложений, сверка памяти с источником истины."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Sequence


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def proposal_hash(content: Mapping[str, Any]) -> str:
    canon = json.dumps(dict(content), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def decide_chat_start(existing: Mapping[str, Any] | None, content_hash: str, conversation_busy: bool) -> str:
    """Что делать с новым запросом чата.
    new            — новый запрос;
    replay         — тот же ключ и содержимое, запрос уже завершён: вернуть сохранённый результат без вызова LLM;
    in_progress    — тот же ключ, запрос ещё выполняется (409);
    conflict_key   — тот же ключ, другое содержимое (409);
    retry_attempt  — прошлая попытка с этим ключом failed/cancelled: новая попытка, старый частичный текст не используется;
    busy           — в диалоге уже выполняется другой запрос (409)."""
    if existing is not None:
        if existing["content_hash"] != content_hash:
            return "conflict_key"
        if existing["status"] == "completed":
            return "replay"
        if existing["status"] == "running":
            return "in_progress"
        return "busy" if conversation_busy else "retry_attempt"
    return "busy" if conversation_busy else "new"


def decide_confirm(proposal: Mapping[str, Any], existing_confirmation: Mapping[str, Any] | None,
                   body_content_hash: str | None) -> str:
    """Что делать с подтверждением. Подтверждение — команда пользователя через API, текст модели его заменить не может.
    replay           — тот же ключ, то же предложение и содержимое: вернуть прежнее обращение;
    conflict_key     — ключ уже использован для другого предложения/содержимого (409);
    hash_mismatch    — пользователь подтверждает не то содержимое, что сейчас в предложении (409);
    superseded       — предложение заменено новой версией (409);
    already_confirmed/rejected (409); do_confirm — выполнить запись."""
    if existing_confirmation is not None:
        same = (str(existing_confirmation["proposal_id"]) == str(proposal["id"])
                and existing_confirmation["content_hash"] == proposal["content_hash"])
        return "replay" if same else "conflict_key"
    if body_content_hash is not None and body_content_hash != proposal["content_hash"]:
        return "hash_mismatch"
    return {"pending": "do_confirm", "superseded": "superseded", "confirmed": "already_confirmed"}.get(
        proposal["status"], "rejected")


def reconcile_memory(points: Sequence[Mapping[str, Any]], rows: Mapping[str, Mapping[str, Any]], user_id: str,
                     ns: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Сверка результатов векторного индекса с Postgres (источником истины).
    Удалённые, чужие и отсутствующие в Postgres записи в контекст не попадают; значение берётся из Postgres,
    а не из индекса. Отставшую версию индекса помечаем, но актуальное значение используем."""
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, str]] = []
    for p in points:
        fid = str(p["fact_id"])
        row = rows.get(fid)
        if row is None:
            dropped.append({"fact_id": fid, "reason": "missing_in_postgres"})
        elif row["deleted"]:
            dropped.append({"fact_id": fid, "reason": "deleted"})
        elif row["user_id"] != user_id or row["ns"] != ns:
            dropped.append({"fact_id": fid, "reason": "OWNER_VIOLATION_FROM_INDEX"})
        else:
            kept.append({"key": row["key"], "value": row["value"], "version": row["version"],
                         "stale_index": p.get("version") != row["version"], "score": p.get("score")})
    return kept, dropped
