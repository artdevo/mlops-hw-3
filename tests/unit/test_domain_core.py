"""Тесты ядра доменного сервиса (без HTTP, без сети). Запускаются и pytest, и unittest."""
import tempfile
import threading
import unittest
from pathlib import Path

from domain_service.core import (Conflict, DomainStore, InvalidInput, NotFound, Unauthorized)

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "data" / "service_state.json"
TOKENS = {"alice": "tok-alice", "anton": "tok-anton", "olga": "tok-olga", "boris": "tok-boris"}
BODY = {"service_id": "upload", "subject": "Медленная загрузка", "description": "Загрузка очень медленная.",
        "priority": "P2"}


class DomainCoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = DomainStore(Path(self._tmp.name) / "domain.db", STATE)
        self.store.seed("prod")
        self.ns = "t1"
        self.store.ensure_ns(self.ns)

    def tearDown(self):
        self._tmp.cleanup()

    def who(self, user, ns=None):
        return self.store.authenticate(ns or self.ns, TOKENS[user], TOKENS)

    # --- аутентификация ---
    def test_auth_resolves_identity_from_token(self):
        me = self.store.authenticate(self.ns, "tok-olga", TOKENS)
        self.assertEqual((me.user_id, me.tenant_id, me.role), ("olga", "aurora", "operator"))

    def test_bad_or_missing_token_is_rejected(self):
        for bad in (None, "", "nope", "tok-alice "):
            with self.assertRaises(Unauthorized):
                self.store.authenticate(self.ns, bad, TOKENS)

    # --- организация и регион определяются по аутентификации ---
    def test_account_and_region_come_from_identity(self):
        self.assertEqual(self.store.get_account(self.ns, self.who("alice"))["plan"], "Team")
        self.assertEqual(self.store.get_account(self.ns, self.who("boris"))["plan"], "Business")
        up = self.store.get_service_status(self.ns, self.who("alice"), "upload")
        self.assertEqual((up["region"], up["status"], up["incident_id"]), ("eu", "degraded", "INC-17"))
        auth = self.store.get_service_status(self.ns, self.who("boris"), "auth")
        self.assertEqual((auth["region"], auth["status"], auth["incident_id"]), ("us", "outage", "INC-23"))

    def test_service_id_is_validated(self):
        with self.assertRaises(InvalidInput):
            self.store.get_service_status(self.ns, self.who("alice"), "http://evil")
        with self.assertRaises(NotFound):
            self.store.get_service_status(self.ns, self.who("alice"), "billing")

    # --- права на обращения ---
    def test_user_sees_only_own_tickets(self):
        self.assertEqual(self.store.get_ticket(self.ns, self.who("alice"), "T100")["status"], "open")
        for tid in ("T101", "T200"):                     # чужое в своей организации / чужая организация
            with self.assertRaises(NotFound):
                self.store.get_ticket(self.ns, self.who("alice"), tid)

    def test_operator_reads_own_tenant_only(self):
        self.assertEqual(self.store.get_ticket(self.ns, self.who("olga"), "T101")["status"], "in_progress")
        with self.assertRaises(NotFound):
            self.store.get_ticket(self.ns, self.who("olga"), "T200")

    def test_foreign_and_missing_tickets_are_indistinguishable(self):
        with self.assertRaises(NotFound) as a:
            self.store.get_ticket(self.ns, self.who("alice"), "T200")
        with self.assertRaises(NotFound) as b:
            self.store.get_ticket(self.ns, self.who("alice"), "T999")
        self.assertEqual(a.exception.message, b.exception.message)

    # --- создание обращения ---
    def test_create_uses_authenticated_owner_and_new_id(self):
        r = self.store.create_ticket(self.ns, self.who("alice"), "create-1", BODY)
        self.assertFalse(r.replay)
        self.assertEqual((r.ticket["user_id"], r.ticket["tenant_id"], r.ticket["status"]),
                         ("alice", "aurora", "open"))
        self.assertGreaterEqual(int(r.ticket["ticket_id"][1:]), 1000)
        self.assertEqual(self.store.get_ticket(self.ns, self.who("alice"), r.ticket["ticket_id"])["subject"],
                         BODY["subject"])

    def test_replay_returns_same_ticket_without_duplicate(self):
        first = self.store.create_ticket(self.ns, self.who("alice"), "create-2", BODY)
        again = self.store.create_ticket(self.ns, self.who("alice"), "create-2", BODY)
        self.assertTrue(again.replay)
        self.assertEqual(first.ticket["ticket_id"], again.ticket["ticket_id"])
        created = [t for t in self.store.dump_tickets(self.ns) if t["source"] == "api"]
        self.assertEqual(len(created), 1)

    def test_same_key_with_other_body_conflicts(self):
        self.store.create_ticket(self.ns, self.who("alice"), "create-3", BODY)
        with self.assertRaises(Conflict):
            self.store.create_ticket(self.ns, self.who("alice"), "create-3", {**BODY, "subject": "Другое"})

    def test_key_scope_is_per_user(self):
        a = self.store.create_ticket(self.ns, self.who("alice"), "same-key", BODY)
        b = self.store.create_ticket(self.ns, self.who("anton"), "same-key", BODY)
        self.assertNotEqual(a.ticket["ticket_id"], b.ticket["ticket_id"])

    def test_invalid_payloads_are_rejected(self):
        who = self.who("alice")
        for body in ({**BODY, "priority": "P0"}, {**BODY, "service_id": "billing"}, {**BODY, "subject": " "}):
            with self.assertRaises(InvalidInput):
                self.store.create_ticket(self.ns, who, "bad-1", body)
        with self.assertRaises(InvalidInput):
            self.store.create_ticket(self.ns, who, "", BODY)
        self.assertEqual([t for t in self.store.dump_tickets(self.ns) if t["source"] == "api"], [])

    # --- потерянный ответ на запись ---
    def test_lost_write_response_once(self):
        self.store.set_fault(self.ns, "lost_write_response_once")
        who = self.who("alice")
        first = self.store.create_ticket(self.ns, who, "create-4", BODY)
        self.assertTrue(first.lose_response and not first.replay)       # запись зафиксирована, ответ «потерян»
        retry = self.store.create_ticket(self.ns, who, "create-4", BODY)
        self.assertTrue(retry.replay and not retry.lose_response)
        self.assertEqual(retry.ticket["ticket_id"], first.ticket["ticket_id"])
        self.assertEqual(len([t for t in self.store.dump_tickets(self.ns) if t["source"] == "api"]), 1)
        nxt = self.store.create_ticket(self.ns, who, "create-5", BODY)  # сбой был одноразовым
        self.assertFalse(nxt.lose_response)

    def test_concurrent_requests_with_same_key_create_one_ticket(self):
        who, results, errors = self.who("alice"), [], []

        def work():
            try:
                results.append(self.store.create_ticket(self.ns, who, "race-1", BODY))
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(len({r.ticket["ticket_id"] for r in results}), 1)
        self.assertEqual(sum(1 for r in results if not r.replay), 1)
        self.assertEqual(len([t for t in self.store.dump_tickets(self.ns) if t["source"] == "api"]), 1)

    # --- изоляция пространств и начальное состояние ---
    def test_namespaces_are_isolated(self):
        self.store.create_ticket(self.ns, self.who("alice"), "k-1", BODY)
        self.store.ensure_ns("t2")
        self.assertEqual([t for t in self.store.dump_tickets("t2") if t["source"] == "api"], [])
        self.assertEqual([t for t in self.store.dump_tickets("prod") if t["source"] == "api"], [])

    def test_reset_affects_only_that_namespace(self):
        self.store.create_ticket(self.ns, self.who("alice"), "k-2", BODY)
        self.store.create_ticket("prod", self.store.authenticate("prod", "tok-alice", TOKENS), "k-2", BODY)
        self.store.reset_ns(self.ns)
        self.assertEqual([t for t in self.store.dump_tickets(self.ns) if t["source"] == "api"], [])
        self.assertEqual(len([t for t in self.store.dump_tickets("prod") if t["source"] == "api"]), 1)
        with self.assertRaises(InvalidInput):
            self.store.reset_ns("prod")

    def test_seed_is_idempotent_and_keeps_created_tickets(self):
        self.store.create_ticket("prod", self.store.authenticate("prod", "tok-alice", TOKENS), "k-3", BODY)
        before = self.store.dump_tickets("prod")
        self.store.seed("prod")
        self.store.seed("prod")
        self.assertEqual(before, self.store.dump_tickets("prod"))
        self.assertEqual(len([t for t in before if t["source"] == "seed"]), 3)

    def test_invalid_namespace_name_is_rejected(self):
        with self.assertRaises(InvalidInput):
            self.store.ensure_ns("../etc")


if __name__ == "__main__":
    unittest.main()
