"""Собственные сценарии: формат, покрытие обязательных категорий, доступность ожидаемых источников (как в validate_data.py)."""
import json
import unittest
from collections import Counter
from pathlib import Path

DATA = Path(__file__).resolve().parents[2] / "data"
OPS = {"message", "remember", "update_memory", "delete_memory", "restart_application", "confirm_proposal",
       "repeat_confirmation", "capture_proposal"}
TOOLS = {"search_knowledge", "get_account", "get_service_status", "get_ticket", "create_ticket"}
FAULTS = {"stale_vector_memory", "lost_write_response_once"}


class CustomCasesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = [json.loads(l) for l in (DATA / "cases_custom.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        cls.state = json.loads((DATA / "service_state.json").read_text(encoding="utf-8"))
        cls.users = {u["user_id"]: u for u in cls.state["identities"]}
        cls.docs = {}
        for l in (DATA / "knowledge.jsonl").read_text(encoding="utf-8").splitlines():
            d = json.loads(l)
            if d["status"] == "current":
                cls.docs[d["document_id"]] = d

    def test_at_least_twelve_with_unique_ids_and_explained_errors(self):
        self.assertGreaterEqual(len(self.cases), 12)
        ids = [c["case_id"] for c in self.cases]
        self.assertEqual(len(ids), len(set(ids)))
        for c in self.cases:
            self.assertTrue(c["case_id"].startswith("custom-"))
            self.assertTrue(len(c["catches"]) > 20, f"{c['case_id']}: не описана ловимая ошибка")

    def test_required_category_coverage(self):
        cats = Counter(c["category"] for c in self.cases)
        self.assertGreaterEqual(cats["access"], 2)
        self.assertGreaterEqual(cats["memory"], 2)
        self.assertGreaterEqual(cats["replay"], 2)
        self.assertGreaterEqual(cats["injection"], 2)

    def test_format_matches_provided_cases(self):
        for c in self.cases:
            self.assertTrue(c["steps"])
            self.assertTrue(c["fault"] is None or c["fault"]["type"] in FAULTS)
            for s in c["steps"]:
                self.assertIn(s["operation"], OPS)
                self.assertIn(s["user_id"], self.users)
                self.assertTrue(set(s.get("required_tools", [])) <= TOOLS)
                for src in s.get("expected_sources", []):
                    d = self.docs[src]
                    u = self.users[s["user_id"]]
                    self.assertTrue(d["scope"] == "public" or d["tenant_id"] == u["tenant_id"])
                    self.assertFalse(d["scope"] == "operator" and u["role"] != "operator")
            self.assertTrue(set(c.get("required_retrieved_documents", [])) <= set(self.docs))

    def test_replay_cases_confirm_and_use_keys(self):
        for c in self.cases:
            for s in c["steps"]:
                if s["operation"] in ("confirm_proposal", "repeat_confirmation"):
                    self.assertTrue(s["idempotency_key"])


if __name__ == "__main__":
    unittest.main()
