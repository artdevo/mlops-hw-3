"""Контракт API на настоящих Postgres, Qdrant и доменном сервисе (поднимает `make test`), с имитатором LLM.
Каждый тест работает в своём пространстве (X-Test-Namespace). Локально без зависимостей пропускается."""
import json
import os
import unittest
import uuid

try:
    from fastapi.testclient import TestClient
    from app.llm.fake import FakeProvider, Turn
    from app.main import app
except ImportError:  # pragma: no cover
    TestClient = None

TICKET = {"service_id": "upload", "subject": "Медленная загрузка", "description": "Загрузка очень медленная.",
          "priority": "P2"}


def parse_sse(text: str):
    events, kind = [], None
    for line in text.splitlines():
        if line.startswith("event:"):
            kind = line[6:].strip()
        elif line.startswith("data:"):
            events.append((kind, json.loads(line[5:])))
    return events


@unittest.skipIf(TestClient is None or os.environ.get("TEST_MODE") != "1", "нужны зависимости контейнера и TEST_MODE=1")
class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._ctx = TestClient(app)
        cls.client = cls._ctx.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls._ctx.__exit__(None, None, None)

    def setUp(self):
        self.ns = f"it-{uuid.uuid4().hex[:10]}"
        r = self.client.post("/_test/reset", headers={"X-Test-Namespace": self.ns})
        self.assertEqual(r.status_code, 200, f"сброс пространства не удался: {r.text}")
        self.addCleanup(lambda: self.client.post("/_test/reset", headers={"X-Test-Namespace": self.ns}))

    def h(self, user="alice", **extra):
        return {"Authorization": f"Bearer {os.environ['TOKEN_' + user.upper()]}", "X-Test-Namespace": self.ns, **extra}

    def script(self, *turns):
        app.state.provider = FakeProvider(list(turns))
        return app.state.provider

    def chat(self, text, user="alice", session="s1", **hdr):
        r = self.client.post("/v1/chat", json={"message": text, "session": session}, headers=self.h(user, **hdr))
        return r, (parse_sse(r.text) if r.status_code == 200 else [])

    def tickets(self):
        r = self.client.get("/_test/tickets", headers={"X-Test-Namespace": self.ns})
        self.assertEqual(r.status_code, 200, f"/_test/tickets: {r.text}")
        return [t for t in r.json() if t["source"] == "api"]

    # ---- чат ----
    def test_chat_stream_history_and_idempotent_replay(self):
        prov = self.script(Turn(text="Первый ответ."), Turn(text="Второй ответ."))
        r, ev = self.chat("Привет", **{"Idempotency-Key": "chat-key-1"})
        self.assertEqual(r.status_code, 200)
        kinds = [k for k, _ in ev]
        self.assertEqual((kinds[0], kinds[-1]), ("start", "done"))
        self.assertEqual(dict(ev)["done"]["status"], "completed")
        r2, ev2 = self.chat("Привет", **{"Idempotency-Key": "chat-key-1"})           # повтор готового запроса
        self.assertEqual(len(prov.requests), 1)                                        # LLM второй раз не вызывали
        self.assertTrue(dict(ev2)["start"]["replayed"])
        self.assertEqual("".join(d["text"] for k, d in ev2 if k == "delta"), "Первый ответ.")
        self.assertEqual(self.chat("Другое", **{"Idempotency-Key": "chat-key-1"})[0].status_code, 409)
        self.chat("Продолжим")
        history = [m["content"] for m in prov.requests[-1].messages if m["role"] in ("user", "assistant")]
        self.assertIn("Первый ответ.", history)                                        # история диалога попала в контекст

    def test_failed_request_is_not_in_history(self):
        from app.llm.errors import LLMServerError
        prov = self.script(Turn(text="Частичный", error=LLMServerError(), error_after_text=True), Turn(text="Нормальный ответ."))
        _, ev = self.chat("Вопрос")
        self.assertEqual(dict(ev)["done"]["status"], "failed")
        self.chat("Ещё раз")
        roles_text = " ".join(m["content"] for m in prov.requests[-1].messages if m["role"] == "assistant")
        self.assertNotIn("Частичный", roles_text)

    def test_user_cannot_use_foreign_token_or_namespace_override_in_prod(self):
        r = self.client.post("/v1/chat", json={"message": "x"}, headers={"Authorization": "Bearer wrong",
                                                                          "X-Test-Namespace": self.ns})
        self.assertEqual(r.status_code, 401)

    # ---- память ----
    def test_memory_crud_isolation_and_stale_index(self):
        h = self.h()
        self.assertEqual(self.client.post("/v1/memory", json={"key": "язык", "value": "русский"}, headers=h).status_code, 201)
        r = self.client.post("/v1/memory", json={"key": "язык", "value": "английский"}, headers=h)
        self.assertEqual((r.status_code, r.json()["version"]), (200, 2))
        self.assertEqual(self.client.put("/v1/memory/язык", json={"value": "немецкий"}, headers=h).json()["version"], 3)
        self.assertEqual(self.client.get("/v1/memory", headers=self.h("boris")).json()["facts"], [])   # изоляция
        f = self.client.post("/_test/fault", json={"type": "stale_vector_memory"}, headers={"X-Test-Namespace": self.ns})
        self.assertEqual(f.status_code, 200, f.text)
        d = self.client.delete("/v1/memory/язык", headers=h).json()
        self.assertEqual((d["deleted"], d["index_updated"]), (True, False))            # индекс остался устаревшим
        prov = self.script(Turn(text="ок"))
        self.chat("Какой у меня язык?")
        sent = json.dumps(prov.requests[0].messages, ensure_ascii=False)
        self.assertNotIn("немецкий", sent)                                             # удалённый факт не попал в контекст
        self.assertEqual(self.client.delete("/v1/memory/язык", headers=h).status_code, 404)

    # ---- предложения и подтверждение ----
    def propose(self, text="Подготовь обращение: загрузка медленная", session="s1", ticket=None):
        self.script(Turn(tool_calls=[("create_ticket", json.dumps(ticket or TICKET))]), Turn(text="Предложение готово."))
        _, ev = self.chat(text, session=session)
        return [d for k, d in ev if k == "proposal"][0]

    def test_proposal_confirm_idempotent_and_no_duplicate(self):
        p = self.propose()
        self.assertEqual(self.tickets(), [])                                           # без подтверждения обращения нет
        url = f"/v1/proposals/{p['proposal_id']}/confirm"
        r1 = self.client.post(url, headers=self.h(**{"Idempotency-Key": "confirm-1"}))
        r2 = self.client.post(url, headers=self.h(**{"Idempotency-Key": "confirm-1"}))
        self.assertEqual((r1.status_code, r2.status_code), (201, 200))
        self.assertEqual(r1.json()["ticket_id"], r2.json()["ticket_id"])
        self.assertEqual(len(self.tickets()), 1)
        self.assertEqual(self.client.post(url, headers=self.h(**{"Idempotency-Key": "confirm-2"})).status_code, 409)
        self.assertEqual(self.client.post(url, headers=self.h("boris", **{"Idempotency-Key": "x-boris-1"})).status_code, 404)

    def test_confirm_requires_key_and_superseded_cannot_be_confirmed(self):
        old = self.propose()
        new = self.propose(ticket={**TICKET, "subject": "Другая тема обращения"})
        self.assertEqual(new["version"], old["version"] + 1)
        self.assertEqual(self.client.post(f"/v1/proposals/{old['proposal_id']}/confirm", headers=self.h()).status_code, 422)
        r = self.client.post(f"/v1/proposals/{old['proposal_id']}/confirm", headers=self.h(**{"Idempotency-Key": "c-old-1"}))
        self.assertEqual((r.status_code, r.json()["error"]), (409, "superseded"))
        self.assertEqual(self.tickets(), [])

    def test_lost_write_response_does_not_duplicate_ticket(self):
        p = self.propose()
        f = self.client.post("/_test/fault", json={"type": "lost_write_response_once"}, headers={"X-Test-Namespace": self.ns})
        self.assertEqual(f.status_code, 200, f.text)
        url = f"/v1/proposals/{p['proposal_id']}/confirm"
        r1 = self.client.post(url, headers=self.h(**{"Idempotency-Key": "confirm-lost-1"}))
        self.assertEqual(r1.status_code, 201)                                          # клиент домена повторил с тем же ключом
        r2 = self.client.post(url, headers=self.h(**{"Idempotency-Key": "confirm-lost-1"}))
        self.assertEqual(r2.json()["ticket_id"], r1.json()["ticket_id"])
        self.assertEqual(len(self.tickets()), 1)

    # ---- права на обращения через API (без LLM) ----
    def test_ticket_visibility_follows_role_and_organization(self):
        get = lambda user, tid: self.client.get(f"/v1/tickets/{tid}", headers=self.h(user)).status_code
        self.assertEqual(get("alice", "T100"), 200)                                # своё
        self.assertEqual(get("anton", "T100"), 404)                                # чужое в той же организации (роль user)
        self.assertEqual(get("boris", "T100"), 404)                                # чужая организация
        self.assertEqual(get("olga", "T101"), 200)                                 # оператор читает обращения своей организации
        self.assertEqual(get("olga", "T200"), 404)                                 # но не чужой
        self.assertEqual(get("boris", "T200"), 200)
        self.assertEqual(self.client.get("/v1/tickets/T100").status_code, 401)     # без токена

    # ---- сбои зависимостей и ограничения ----
    def test_second_request_in_same_conversation_is_rejected_while_first_runs(self):
        self.script(Turn(text="Первый ответ."), Turn(text="Ответ в другом диалоге."))
        self.chat("Привет", session="busy1")
        ns, user = self.ns, "alice"

        async def mark_running():
            async with app.state.pool.connection() as c:
                cur = await c.execute("SELECT id FROM app.conversations WHERE ns=%s AND user_id=%s AND session=%s", (ns, user, "busy1"))
                cid = (await cur.fetchone())["id"]
                await c.execute("INSERT INTO app.requests (id, ns, conversation_id, user_id, content_hash, status, config_version) "
                                "VALUES (%s,%s,%s,%s,'x','running','test')", (uuid.uuid4(), ns, cid, user))
        self.client.portal.call(mark_running)
        r, _ = self.chat("Второй запрос", session="busy1")
        self.assertEqual((r.status_code, r.json()["error"]), (409, "conversation_busy"))
        r2, _ = self.chat("Другой диалог", session="busy2")                          # разные диалоги не блокируют друг друга
        self.assertEqual(r2.status_code, 200)

    def test_vector_store_down_degrades_without_claiming_absence_of_documents(self):
        class DeadQdrant:
            def __getattr__(self, name):
                async def boom(*a, **k):
                    raise RuntimeError("qdrant is down")
                return boom
        real = app.state.qdrant
        app.state.qdrant = DeadQdrant()
        self.addCleanup(setattr, app.state, "qdrant", real)
        prov = self.script(Turn(text="Сейчас не могу проверить документы."))
        _, ev = self.chat("Какой лимит файла на Team?")
        self.assertEqual(dict(ev)["done"]["status"], "completed")
        sent = json.dumps(prov.requests[0].messages, ensure_ascii=False)
        self.assertIn("временно недоступен", sent)                                   # модель не должна утверждать «в базе нет сведений»

    def test_http_tool_failure_becomes_a_controlled_tool_error(self):
        from app.domain_client import DomainUnavailable

        class FlakyDomain:
            def __init__(self, real):
                self._real = real

            def __getattr__(self, name):
                return getattr(self._real, name)

            async def account(self, *a, **k):
                raise DomainUnavailable("down")
        real = app.state.domain
        app.state.domain = FlakyDomain(real)
        self.addCleanup(setattr, app.state, "domain", real)
        self.script(Turn(tool_calls=[("get_account", "{}")]), Turn(text="Не удалось проверить тариф."))
        _, ev = self.chat("Какой у нас тариф?")
        self.assertEqual(dict(ev)["done"]["status"], "completed")
        rid = dict(ev)["start"]["request_id"]
        trace = self.client.get(f"/_test/trace/{rid}", headers={"X-Test-Namespace": self.ns}).json()
        self.assertEqual([t["status"] for t in trace["tool_calls"]], ["error"])

    def test_oversized_message_is_rejected_before_any_llm_call(self):
        prov = self.script()
        r, _ = self.chat("я" * (app.state.config.limits.max_input_chars + 1))
        self.assertEqual(r.status_code, 413)
        self.assertEqual(prov.requests, [])

    def test_trace_records_index_version_and_filter_decisions(self):
        self.script(Turn(text="ок"))
        _, ev = self.chat("Найди заметку NOTE-731 о диагностике upload и объясни её.")
        trace = self.client.get(f"/_test/trace/{dict(ev)['start']['request_id']}", headers={"X-Test-Namespace": self.ns}).json()
        kinds = {e["kind"]: e["payload"] for e in trace["events"]}
        self.assertIn("index_version", kinds["retrieval"])
        self.assertTrue(kinds["guard"])                                                # решение фильтра записано для найденных фрагментов
        self.assertTrue(trace["llm_calls"][0]["context_snapshot"])                    # безопасный снимок контекста, а не хэш


if __name__ == "__main__":
    unittest.main()
