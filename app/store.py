"""SQL-слой: диалоги, запросы, предложения обращений, подтверждения и запись событий (трассы) запроса."""
from __future__ import annotations

import json
import uuid
from typing import Any

from psycopg.types.json import Jsonb

from .agent.loop import AgentEvent
from .policy import proposal_hash

IDEM_KEY_RE = r"^[A-Za-z0-9._:-]{1,128}$"


# ---- диалоги и запросы ---------------------------------------------------------------------------------------------
async def get_or_create_conversation(conn, ns: str, user_id: str, tenant_id: str, session: str) -> uuid.UUID:
    cur = await conn.execute(
        "INSERT INTO app.conversations (id, ns, user_id, tenant_id, session) VALUES (%s,%s,%s,%s,%s) "
        "ON CONFLICT (ns, user_id, session) DO UPDATE SET tenant_id = EXCLUDED.tenant_id RETURNING id",
        (uuid.uuid4(), ns, user_id, tenant_id, session))
    return (await cur.fetchone())["id"]


async def lock_conversation(conn, conversation_id: uuid.UUID) -> None:
    """Сериализует решения о запросах одного диалога (действует до конца транзакции)."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(conversation_id),))


async def find_request_by_key(conn, ns: str, user_id: str, key: str) -> dict | None:
    cur = await conn.execute("SELECT * FROM app.requests WHERE ns=%s AND user_id=%s AND idempotency_key=%s",
                             (ns, user_id, key))
    return await cur.fetchone()


async def conversation_busy(conn, conversation_id: uuid.UUID) -> bool:
    cur = await conn.execute("SELECT 1 FROM app.requests WHERE conversation_id=%s AND status='running' LIMIT 1",
                             (conversation_id,))
    return await cur.fetchone() is not None


async def insert_request(conn, *, request_id: uuid.UUID, ns: str, conversation_id: uuid.UUID, user_id: str,
                         key: str | None, content_hash: str, config_version: str, attempt: int = 1,
                         retry_of: uuid.UUID | None = None) -> None:
    await conn.execute(
        "INSERT INTO app.requests (id, ns, conversation_id, user_id, idempotency_key, content_hash, attempt, status, "
        "config_version, retry_of) VALUES (%s,%s,%s,%s,%s,%s,%s,'running',%s,%s)",
        (request_id, ns, conversation_id, user_id, key, content_hash, attempt, config_version, retry_of))


async def release_key(conn, request_id: uuid.UUID) -> None:
    """Предыдущая неудачная попытка отдаёт ключ новой (ключ уникален); связь хранится в retry_of новой строки."""
    await conn.execute("UPDATE app.requests SET idempotency_key = NULL WHERE id=%s", (request_id,))


async def load_history(pool, conversation_id: uuid.UUID, limit: int = 12) -> list[dict[str, str]]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT role, content FROM (SELECT id, role, content FROM app.messages WHERE conversation_id=%s "
            "ORDER BY id DESC LIMIT %s) t ORDER BY id", (conversation_id, limit))
        return list(await cur.fetchall())


async def get_request(pool, ns: str, user_id: str, request_id: uuid.UUID) -> dict | None:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT * FROM app.requests WHERE id=%s AND ns=%s AND user_id=%s",
                                 (request_id, ns, user_id))
        return await cur.fetchone()


async def stored_answer(pool, request_id: uuid.UUID) -> str | None:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT content FROM app.messages WHERE request_id=%s AND role='assistant' "
                                 "ORDER BY id DESC LIMIT 1", (request_id,))
        row = await cur.fetchone()
        return row["content"] if row else None


async def fail_orphaned_requests(pool) -> int:
    """После перезапуска приложения запросы в состоянии running уже никто не выполняет."""
    async with pool.connection() as conn:
        cur = await conn.execute("UPDATE app.requests SET status='failed', status_reason='interrupted_by_restart', "
                                 "finished_at=now() WHERE status='running' RETURNING id")
        return len(await cur.fetchall())


# ---- предложения обращений -----------------------------------------------------------------------------------------
async def create_proposal(pool, ns: str, conversation_id: uuid.UUID, user_id: str, content: dict[str, Any]) -> dict:
    """Новое предложение замещает прежнее pending-предложение диалога (его подтвердить уже нельзя).
    Одинаковое содержимое не плодит предложений."""
    h = proposal_hash(content)
    async with pool.connection() as conn:
        async with conn.transaction():
            await lock_conversation(conn, conversation_id)
            cur = await conn.execute("SELECT * FROM app.proposals WHERE conversation_id=%s AND status='pending' "
                                     "ORDER BY created_at DESC LIMIT 1 FOR UPDATE", (conversation_id,))
            latest = await cur.fetchone()
            if latest and latest["content_hash"] == h:
                return _proposal_view(latest)
            version = 1
            if latest:
                await conn.execute("UPDATE app.proposals SET status='superseded' WHERE id=%s", (latest["id"],))
                version = latest["version"] + 1
            cur = await conn.execute(
                "INSERT INTO app.proposals (id, ns, conversation_id, user_id, version, content, content_hash, status) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,'pending') RETURNING *",
                (uuid.uuid4(), ns, conversation_id, user_id, version, Jsonb(content), h))
            return _proposal_view(await cur.fetchone())


def _proposal_view(row: dict) -> dict:
    return {"proposal_id": str(row["id"]), "version": row["version"], "status": row["status"],
            "content": row["content"], "content_hash": row["content_hash"], "ticket_id": row["ticket_id"]}


async def latest_proposal(pool, ns: str, user_id: str, session: str) -> dict | None:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT p.* FROM app.proposals p JOIN app.conversations c ON c.id = p.conversation_id "
            "WHERE p.ns=%s AND p.user_id=%s AND c.session=%s ORDER BY p.created_at DESC LIMIT 1", (ns, user_id, session))
        row = await cur.fetchone()
        return _proposal_view(row) if row else None


async def get_proposal_for_update(conn, ns: str, user_id: str, proposal_id: uuid.UUID) -> dict | None:
    cur = await conn.execute("SELECT * FROM app.proposals WHERE id=%s AND ns=%s AND user_id=%s FOR UPDATE",
                             (proposal_id, ns, user_id))
    return await cur.fetchone()


async def get_confirmation(conn, ns: str, user_id: str, key: str) -> dict | None:
    cur = await conn.execute("SELECT * FROM app.confirmations WHERE ns=%s AND user_id=%s AND idempotency_key=%s",
                             (ns, user_id, key))
    return await cur.fetchone()


async def record_confirmation(conn, ns: str, user_id: str, key: str, proposal: dict, ticket_id: str) -> None:
    await conn.execute("UPDATE app.proposals SET status='confirmed', ticket_id=%s WHERE id=%s", (ticket_id, proposal["id"]))
    await conn.execute("INSERT INTO app.confirmations (ns, user_id, idempotency_key, proposal_id, content_hash, ticket_id) "
                       "VALUES (%s,%s,%s,%s,%s,%s)", (ns, user_id, key, proposal["id"], proposal["content_hash"], ticket_id))


# ---- запись событий запроса ----------------------------------------------------------------------------------------
class PgRequestRepo:
    """Сохраняет события цикла агента, трассу и итог запроса. Ошибки записи трассы не должны ронять запрос."""

    def __init__(self, pool, ns: str):
        self.pool, self.ns = pool, ns
        self._seq: dict[uuid.UUID, int] = {}

    async def trace(self, request_id: uuid.UUID, kind: str, payload: Any) -> None:
        self._seq[request_id] = self._seq.get(request_id, 0) + 1
        async with self.pool.connection() as conn:
            await conn.execute("INSERT INTO app.trace_events (ns, request_id, seq, kind, payload) VALUES (%s,%s,%s,%s,%s)",
                               (self.ns, request_id, self._seq[request_id], kind, Jsonb(payload)))

    async def record_event(self, request_id: uuid.UUID, ev: AgentEvent) -> None:
        d = ev.data
        if ev.kind == "llm_call":
            async with self.pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO app.llm_calls (ns, request_id, step, retry, model, prompt_version, params, context_snapshot, "
                    "output_text, input_tokens, output_tokens, tokens_estimated, ttft_ms, duration_ms, status, error, cost, cost_note) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (self.ns, request_id, d["step"], d["retry"], d["model"], d["prompt_version"],
                     Jsonb({"tools": d["tool_calls"]}), Jsonb(d["messages"]), d["output_text"], d["input_tokens"],
                     d["output_tokens"], d["tokens_estimated"], d["ttft_ms"], d["duration_ms"], d["status"], d["error"],
                     d.get("cost"), d.get("cost_note")))
        elif ev.kind == "tool":
            try:
                args: Any = json.loads(d["args"] or "{}")
            except ValueError:
                args = {"_raw": str(d["args"])[:500]}
            async with self.pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO app.tool_calls (ns, request_id, step, name, args, result, status, duration_ms) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (self.ns, request_id, d["step"], d["name"], Jsonb(args), Jsonb(d["result"]), d["status"],
                     d["duration_ms"]))

    async def finish(self, request_id: uuid.UUID, *, conversation_id: uuid.UUID, status: str, reason: str | None,
                     final: dict | None, user_text: str, assistant_text: str | None) -> None:
        f = final or {}
        usage = f.get("usage", {})
        async with self.pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE app.requests SET status=%s, status_reason=%s, finished_at=now(), first_text_ms=%s, total_ms=%s, "
                    "llm_calls=%s, input_tokens=%s, output_tokens=%s, cost=%s, cost_note=%s, result=%s WHERE id=%s",
                    (status, reason, f.get("first_text_ms"), f.get("total_ms"), usage.get("llm_calls", 0),
                     usage.get("input_tokens", 0), usage.get("output_tokens", 0), f.get("cost"), f.get("cost_note"),
                     Jsonb({"sources": f.get("sources", []), "invalid_citations": f.get("invalid_citations", []),
                            "partial": f.get("partial", False)}), request_id))
                if status == "completed" and assistant_text is not None:   # в историю попадают только завершённые реплики
                    await conn.execute("INSERT INTO app.messages (ns, conversation_id, request_id, role, content) "
                                       "VALUES (%s,%s,%s,'user',%s), (%s,%s,%s,'assistant',%s)",
                                       (self.ns, conversation_id, request_id, user_text,
                                        self.ns, conversation_id, request_id, assistant_text))
