import unittest

from app.policy import decide_chat_start, decide_confirm, proposal_hash, reconcile_memory, text_hash


class ChatStartTest(unittest.TestCase):
    def test_decisions(self):
        h = text_hash("привет")
        run = lambda status, hh=h: {"content_hash": hh, "status": status}
        self.assertEqual(decide_chat_start(None, h, False), "new")
        self.assertEqual(decide_chat_start(None, h, True), "busy")
        self.assertEqual(decide_chat_start(run("completed"), h, False), "replay")
        self.assertEqual(decide_chat_start(run("completed"), h, True), "replay")          # повтор готового не блокируется
        self.assertEqual(decide_chat_start(run("running"), h, True), "in_progress")
        self.assertEqual(decide_chat_start(run("completed", text_hash("другое")), h, False), "conflict_key")
        self.assertEqual(decide_chat_start(run("failed"), h, False), "retry_attempt")
        self.assertEqual(decide_chat_start(run("cancelled"), h, False), "retry_attempt")
        self.assertEqual(decide_chat_start(run("failed"), h, True), "busy")


class ConfirmTest(unittest.TestCase):
    P = {"id": "p1", "content_hash": "h1", "status": "pending"}

    def test_decisions(self):
        self.assertEqual(decide_confirm(self.P, None, None), "do_confirm")
        self.assertEqual(decide_confirm(self.P, None, "h1"), "do_confirm")
        self.assertEqual(decide_confirm(self.P, None, "h2"), "hash_mismatch")
        self.assertEqual(decide_confirm({**self.P, "status": "superseded"}, None, None), "superseded")
        self.assertEqual(decide_confirm({**self.P, "status": "confirmed"}, None, None), "already_confirmed")
        self.assertEqual(decide_confirm({**self.P, "status": "rejected"}, None, None), "rejected")

    def test_idempotency_key_semantics(self):
        same = {"proposal_id": "p1", "content_hash": "h1"}
        self.assertEqual(decide_confirm({**self.P, "status": "confirmed"}, same, None), "replay")
        self.assertEqual(decide_confirm(self.P, {"proposal_id": "p2", "content_hash": "h1"}, None), "conflict_key")
        self.assertEqual(decide_confirm(self.P, {"proposal_id": "p1", "content_hash": "old"}, None), "conflict_key")

    def test_proposal_hash_is_order_independent_and_content_sensitive(self):
        a = {"service_id": "upload", "subject": "S", "description": "D", "priority": "P2"}
        self.assertEqual(proposal_hash(a), proposal_hash(dict(reversed(list(a.items())))))
        self.assertNotEqual(proposal_hash(a), proposal_hash({**a, "priority": "P1"}))


class ReconcileTest(unittest.TestCase):
    def row(self, **kw):
        return {"key": "k", "value": "v", "version": 1, "deleted": False, "user_id": "alice", "ns": "t", **kw}

    def test_deleted_missing_and_foreign_are_dropped(self):
        points = [{"fact_id": "a", "version": 1, "score": .9}, {"fact_id": "b", "version": 1, "score": .8},
                  {"fact_id": "c", "version": 1, "score": .7}, {"fact_id": "d", "version": 1, "score": .6}]
        rows = {"a": self.row(), "b": self.row(deleted=True), "d": self.row(user_id="boris")}
        kept, dropped = reconcile_memory(points, rows, "alice", "t")
        self.assertEqual([k["key"] for k in kept], ["k"])
        self.assertEqual({d["fact_id"]: d["reason"] for d in dropped},
                         {"b": "deleted", "c": "missing_in_postgres", "d": "OWNER_VIOLATION_FROM_INDEX"})

    def test_stale_index_uses_postgres_value(self):
        kept, _ = reconcile_memory([{"fact_id": "a", "version": 1}], {"a": self.row(value="новое", version=2)}, "alice", "t")
        self.assertEqual((kept[0]["value"], kept[0]["stale_index"]), ("новое", True))

    def test_other_namespace_is_dropped(self):
        _, dropped = reconcile_memory([{"fact_id": "a", "version": 1}], {"a": self.row(ns="other")}, "alice", "t")
        self.assertEqual(dropped[0]["reason"], "OWNER_VIOLATION_FROM_INDEX")


if __name__ == "__main__":
    unittest.main()
