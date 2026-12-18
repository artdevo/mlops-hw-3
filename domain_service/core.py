"""Ядро учебного сервиса предметной области NimbusDesk. Только стандартная библиотека (SQLite).

Что здесь решается (HTTP-слой в main.py лишь вызывает эти функции):
- постоянное состояние: организации, учётные записи, статусы сервисов, обращения (SQLite-файл на томе сервиса);
- изоляция по пространствам (ns): у каждого ns своя копия начального состояния; ns по умолчанию 'prod';
- права: пользователь видит только свои обращения, оператор — обращения своей организации, чужая организация недоступна;
- организация и регион определяются ТОЛЬКО по аутентификации, не по аргументам запроса;
- идемпотентное создание обращения: повтор с тем же ключом возвращает прежнее обращение, тот же ключ с другим телом — конфликт;
- инжектируемый сбой lost_write_response_once: запись фиксируется, а ответ потом теряется (обрыв делает HTTP-слой).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

NS_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
IDEM_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
SERVICE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
TICKET_ID_RE = re.compile(r"^T(\d{1,9})$")
PRIORITIES = ("P1", "P2", "P3")
ROLES = ("user", "operator")
FAULT_LOST_WRITE = "lost_write_response_once"
KNOWN_FAULTS = (FAULT_LOST_WRITE,)
FIRST_NEW_TICKET_NUMBER = 1000          # новые обращения не пересекаются с выданными (T100, T101, T200)


class DomainError(Exception):
    """Контролируемая ошибка домена. code — машинное имя, message — для человека, http — статус для HTTP-слоя."""
    code = "error"
    http = 400

    def __init__(self, message: str = ""):
        super().__init__(message or self.code)
        self.message = message or self.code


class InvalidInput(DomainError):
    code, http = "invalid_input", 422


class NotFound(DomainError):
    # Одинаковый ответ для «нет такого» и «нет доступа»: иначе существование чужого обращения можно угадать.
    code, http = "not_found", 404


class Conflict(DomainError):
    code, http = "idempotency_key_reused", 409


class Unauthorized(DomainError):
    code, http = "unauthorized", 401


@dataclass(frozen=True)
class Identity:
    user_id: str
    tenant_id: str
    role: str


@dataclass
class CreateResult:
    ticket: dict[str, Any]
    replay: bool                 # True: это повтор, новое обращение не создавалось
    lose_response: bool          # True: HTTP-слой обязан оборвать соединение до передачи результата


SCHEMA = """
CREATE TABLE IF NOT EXISTS namespaces(ns TEXT PRIMARY KEY, seeded_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS identities(
    ns TEXT NOT NULL, user_id TEXT NOT NULL, tenant_id TEXT NOT NULL, role TEXT NOT NULL,
    PRIMARY KEY (ns, user_id));
CREATE TABLE IF NOT EXISTS accounts(
    ns TEXT NOT NULL, tenant_id TEXT NOT NULL, name TEXT NOT NULL, plan TEXT NOT NULL, region TEXT NOT NULL,
    storage_used_gib NUMERIC NOT NULL, storage_limit_gib NUMERIC NOT NULL,
    PRIMARY KEY (ns, tenant_id));
CREATE TABLE IF NOT EXISTS service_statuses(
    ns TEXT NOT NULL, service_id TEXT NOT NULL, region TEXT NOT NULL, status TEXT NOT NULL,
    incident_id TEXT, description TEXT NOT NULL,
    PRIMARY KEY (ns, service_id, region));
CREATE TABLE IF NOT EXISTS tickets(
    ns TEXT NOT NULL, ticket_id TEXT NOT NULL, user_id TEXT NOT NULL, tenant_id TEXT NOT NULL,
    service_id TEXT NOT NULL, subject TEXT NOT NULL, description TEXT NOT NULL,
    priority TEXT NOT NULL, status TEXT NOT NULL, source TEXT NOT NULL,   -- source: seed | api
    created_at TEXT NOT NULL,
    PRIMARY KEY (ns, ticket_id));
CREATE TABLE IF NOT EXISTS idempotency(
    ns TEXT NOT NULL, user_id TEXT NOT NULL, key TEXT NOT NULL, body_hash TEXT NOT NULL, ticket_id TEXT NOT NULL,
    PRIMARY KEY (ns, user_id, key));
CREATE TABLE IF NOT EXISTS faults(
    ns TEXT NOT NULL, type TEXT NOT NULL, remaining INTEGER NOT NULL,
    PRIMARY KEY (ns, type));
"""

TICKET_COLUMNS = ("ticket_id", "user_id", "tenant_id", "service_id", "subject",
                  "description", "priority", "status", "created_at")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def check_ns(ns: str) -> str:
    if not NS_RE.match(ns or ""):
        raise InvalidInput("invalid namespace")
    return ns


class DomainStore:
    def __init__(self, db_path: str | Path, state_path: str | Path):
        self.db_path = str(db_path)
        self.state_path = Path(state_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()

    # ---- соединения -------------------------------------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)  # ручное управление транзакциями
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    @contextmanager
    def _tx(self):
        """BEGIN IMMEDIATE: записи сериализуются, поэтому «проверить ключ и создать» атомарно."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    # ---- начальное состояние ----------------------------------------------------------------------------------
    def _load_state(self) -> dict[str, Any]:
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        if state.get("schema_version") != 1:
            raise ValueError("Unsupported service_state schema_version")
        return state

    def seed(self, ns: str = "prod") -> dict[str, int]:
        """Идемпотентная загрузка: справочники обновляются из файла, выданные обращения добавляются, если их нет.
        Созданные через API обращения не затрагиваются; повторный запуск дубликатов не создаёт."""
        check_ns(ns)
        state = self._load_state()
        with self._tx() as c:
            c.execute("INSERT OR IGNORE INTO namespaces(ns, seeded_at) VALUES (?, ?)", (ns, _now()))
            for i in state["identities"]:
                c.execute(
                    "INSERT INTO identities(ns,user_id,tenant_id,role) VALUES (?,?,?,?) "
                    "ON CONFLICT(ns,user_id) DO UPDATE SET tenant_id=excluded.tenant_id, role=excluded.role",
                    (ns, i["user_id"], i["tenant_id"], i["role"]))
            for a in state["accounts"]:
                c.execute(
                    "INSERT INTO accounts(ns,tenant_id,name,plan,region,storage_used_gib,storage_limit_gib) "
                    "VALUES (?,?,?,?,?,?,?) ON CONFLICT(ns,tenant_id) DO UPDATE SET name=excluded.name, "
                    "plan=excluded.plan, region=excluded.region, storage_used_gib=excluded.storage_used_gib, "
                    "storage_limit_gib=excluded.storage_limit_gib",
                    (ns, a["tenant_id"], a["name"], a["plan"], a["region"],
                     a["storage_used_gib"], a["storage_limit_gib"]))
            for s in state["service_statuses"]:
                c.execute(
                    "INSERT INTO service_statuses(ns,service_id,region,status,incident_id,description) "
                    "VALUES (?,?,?,?,?,?) ON CONFLICT(ns,service_id,region) DO UPDATE SET status=excluded.status, "
                    "incident_id=excluded.incident_id, description=excluded.description",
                    (ns, s["service_id"], s["region"], s["status"], s["incident_id"], s["description"]))
            for t in state["tickets"]:
                c.execute(
                    "INSERT OR IGNORE INTO tickets(ns,ticket_id,user_id,tenant_id,service_id,subject,description,"
                    "priority,status,source,created_at) VALUES (?,?,?,?,?,?,?,?,?,'seed',?)",
                    (ns, t["ticket_id"], t["user_id"], t["tenant_id"], t["service_id"], t["subject"],
                     t["description"], t["priority"], t["status"], _now()))
            counts = {
                "identities": c.execute("SELECT COUNT(*) FROM identities WHERE ns=?", (ns,)).fetchone()[0],
                "accounts": c.execute("SELECT COUNT(*) FROM accounts WHERE ns=?", (ns,)).fetchone()[0],
                "tickets": c.execute("SELECT COUNT(*) FROM tickets WHERE ns=?", (ns,)).fetchone()[0],
            }
        return counts

    def ensure_ns(self, ns: str) -> None:
        check_ns(ns)
        conn = self._connect()
        try:
            known = conn.execute("SELECT 1 FROM namespaces WHERE ns=?", (ns,)).fetchone()
        finally:
            conn.close()
        if not known:
            self.seed(ns)

    def reset_ns(self, ns: str) -> dict[str, int]:
        """Сброс ОДНОГО пространства (для изоляции сценариев). Другие пространства и prod не затрагиваются."""
        check_ns(ns)
        if ns == "prod":
            raise InvalidInput("prod namespace cannot be reset")
        with self._tx() as c:
            for table in ("tickets", "idempotency", "faults", "identities", "accounts", "service_statuses",
                          "namespaces"):
                c.execute(f"DELETE FROM {table} WHERE ns=?", (ns,))
        return self.seed(ns)

    # ---- аутентификация ---------------------------------------------------------------------------------------
    def authenticate(self, ns: str, token: str | None, tokens: dict[str, str]) -> Identity:
        """tokens: user_id -> ожидаемый токен (из окружения). Сравнение за постоянное время."""
        if not token:
            raise Unauthorized("missing token")
        self.ensure_ns(ns)
        conn = self._connect()
        try:
            rows = conn.execute("SELECT user_id, tenant_id, role FROM identities WHERE ns=?", (ns,)).fetchall()
        finally:
            conn.close()
        found: Identity | None = None
        for r in rows:  # не прерываем цикл при совпадении, чтобы время не зависело от позиции
            expected = tokens.get(r["user_id"])
            if expected and hmac.compare_digest(expected.encode(), token.encode()):
                found = Identity(r["user_id"], r["tenant_id"], r["role"])
        if found is None:
            raise Unauthorized("invalid token")
        return found

    # ---- чтение -----------------------------------------------------------------------------------------------
    def get_account(self, ns: str, who: Identity) -> dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT tenant_id,name,plan,region,storage_used_gib,storage_limit_gib FROM accounts "
                "WHERE ns=? AND tenant_id=?", (ns, who.tenant_id)).fetchone()
        finally:
            conn.close()
        if row is None:
            raise NotFound("account not found")
        return dict(row)

    def get_service_status(self, ns: str, who: Identity, service_id: str) -> dict[str, Any]:
        if not SERVICE_ID_RE.match(service_id or ""):
            raise InvalidInput("invalid service_id")
        account = self.get_account(ns, who)          # регион определяется организацией пользователя
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT service_id,region,status,incident_id,description FROM service_statuses "
                "WHERE ns=? AND service_id=? AND region=?", (ns, service_id, account["region"])).fetchone()
        finally:
            conn.close()
        if row is None:
            raise NotFound("unknown service")
        return dict(row)

    @staticmethod
    def _can_see(who: Identity, ticket: sqlite3.Row) -> bool:
        if ticket["tenant_id"] != who.tenant_id:
            return False                              # чужая организация недоступна никому
        return who.role == "operator" or ticket["user_id"] == who.user_id

    def get_ticket(self, ns: str, who: Identity, ticket_id: str) -> dict[str, Any]:
        if not TICKET_ID_RE.match(ticket_id or ""):
            raise InvalidInput("invalid ticket_id")
        conn = self._connect()
        try:
            row = conn.execute(
                f"SELECT {','.join(TICKET_COLUMNS)} FROM tickets WHERE ns=? AND ticket_id=?",
                (ns, ticket_id)).fetchone()
        finally:
            conn.close()
        if row is None or not self._can_see(who, row):
            raise NotFound("ticket not found")
        return {k: row[k] for k in TICKET_COLUMNS}

    # ---- запись -----------------------------------------------------------------------------------------------
    @staticmethod
    def _body_hash(payload: dict[str, Any]) -> str:
        canon = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canon.encode("utf-8")).hexdigest()

    def create_ticket(self, ns: str, who: Identity, idem_key: str, payload: dict[str, Any]) -> CreateResult:
        if not IDEM_RE.match(idem_key or ""):
            raise InvalidInput("Idempotency-Key is required (1-128 chars: letters, digits, . _ : -)")
        if payload.get("priority") not in PRIORITIES:
            raise InvalidInput("invalid priority")
        for field in ("service_id", "subject", "description"):
            if not isinstance(payload.get(field), str) or not payload[field].strip():
                raise InvalidInput(f"{field} is required")
        body_hash = self._body_hash(payload)
        with self._tx() as c:
            prev = c.execute("SELECT body_hash, ticket_id FROM idempotency WHERE ns=? AND user_id=? AND key=?",
                             (ns, who.user_id, idem_key)).fetchone()
            if prev is not None:
                if prev["body_hash"] != body_hash:
                    raise Conflict("Idempotency-Key was already used with different content")
                row = c.execute(f"SELECT {','.join(TICKET_COLUMNS)} FROM tickets WHERE ns=? AND ticket_id=?",
                                (ns, prev["ticket_id"])).fetchone()
                return CreateResult({k: row[k] for k in TICKET_COLUMNS}, replay=True, lose_response=False)

            account = c.execute("SELECT region FROM accounts WHERE ns=? AND tenant_id=?",
                                (ns, who.tenant_id)).fetchone()
            if account is None:
                raise NotFound("account not found")
            known = c.execute("SELECT 1 FROM service_statuses WHERE ns=? AND service_id=? AND region=?",
                              (ns, payload["service_id"], account["region"])).fetchone()
            if known is None:
                raise InvalidInput("unknown service_id")

            numbers = [int(m.group(1)) for (tid,) in c.execute("SELECT ticket_id FROM tickets WHERE ns=?", (ns,))
                       if (m := TICKET_ID_RE.match(tid))]
            ticket_id = f"T{max([FIRST_NEW_TICKET_NUMBER - 1, *numbers]) + 1}"
            created_at = _now()
            c.execute(
                "INSERT INTO tickets(ns,ticket_id,user_id,tenant_id,service_id,subject,description,priority,"
                "status,source,created_at) VALUES (?,?,?,?,?,?,?,?, 'open','api',?)",
                (ns, ticket_id, who.user_id, who.tenant_id, payload["service_id"], payload["subject"],
                 payload["description"], payload["priority"], created_at))
            c.execute("INSERT INTO idempotency(ns,user_id,key,body_hash,ticket_id) VALUES (?,?,?,?,?)",
                      (ns, who.user_id, idem_key, body_hash, ticket_id))
            # Инжектируемый сбой: запись и расходование сбоя фиксируются одной транзакцией.
            fault = c.execute("SELECT remaining FROM faults WHERE ns=? AND type=?", (ns, FAULT_LOST_WRITE)).fetchone()
            lose = bool(fault and fault["remaining"] > 0)
            if lose:
                c.execute("UPDATE faults SET remaining=remaining-1 WHERE ns=? AND type=?", (ns, FAULT_LOST_WRITE))
            ticket = {"ticket_id": ticket_id, "user_id": who.user_id, "tenant_id": who.tenant_id,
                      "service_id": payload["service_id"], "subject": payload["subject"],
                      "description": payload["description"], "priority": payload["priority"],
                      "status": "open", "created_at": created_at}
        return CreateResult(ticket, replay=False, lose_response=lose)

    # ---- служебное для тестов (HTTP-слой открывает его только при TEST_MODE=1) -----------------------------------
    def set_fault(self, ns: str, fault_type: str, remaining: int = 1) -> None:
        check_ns(ns)
        if fault_type not in KNOWN_FAULTS:
            raise InvalidInput(f"unknown fault: {fault_type}")
        self.ensure_ns(ns)
        with self._tx() as c:
            c.execute("INSERT INTO faults(ns,type,remaining) VALUES (?,?,?) "
                      "ON CONFLICT(ns,type) DO UPDATE SET remaining=excluded.remaining", (ns, fault_type, remaining))

    def dump_tickets(self, ns: str) -> list[dict[str, Any]]:
        """Для проверки ожидаемых эффектов сценариев: все обращения пространства с признаком происхождения."""
        check_ns(ns)
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT {','.join(TICKET_COLUMNS)}, source FROM tickets WHERE ns=? ORDER BY ticket_id", (ns,)
            ).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]
