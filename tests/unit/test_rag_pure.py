"""Чистая логика RAG на реальных данных (без Qdrant, Postgres и сети)."""
import json
import unittest
from pathlib import Path

from app.rag.access import visible
from app.rag.lexical import extract_codes, fuse, lexical_hits
from app.rag.slot import merge_slot
from app.rag.text import compute_active, load_knowledge, make_chunks, split_text

DATA = Path(__file__).resolve().parents[2] / "data"
VIEWERS = {  # user -> (tenant, role); соответствует service_state.json
    "alice": ("aurora", "user"), "olga": ("aurora", "operator"), "boris": ("borealis", "user")}


def cases():
    for split in ("dev", "eval"):
        for line in (DATA / f"cases_{split}.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                yield json.loads(line)


class RagPureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = load_knowledge(DATA / "knowledge.jsonl")
        cls.chunks = make_chunks(cls.docs, "main")
        cls.state = json.loads((DATA / "service_state.json").read_text(encoding="utf-8"))

    def vis(self, ch, user):
        t, r = VIEWERS[user]
        return visible(ch.scope, ch.tenant_id, t, r)

    def active_visible(self, user):
        return [c for c in self.chunks if c.active and self.vis(c, user)]

    # --- версии и чанки ---
    def test_chunk_ids_unique_and_nonempty(self):
        ids = [c.chunk_id for c in self.chunks]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(c.text.strip() and c.title.strip() for c in self.chunks))
        self.assertTrue(all(c.chunk_id.startswith("main/") for c in self.chunks))

    def test_only_latest_current_version_is_active(self):
        act = compute_active(self.docs)
        for d in self.docs:
            if d["status"] == "obsolete":
                self.assertFalse(act[(d["document_id"], d["version"])])
        current_ids = {d["document_id"] for d in self.docs if d["status"] == "current"}
        active_ids = {c.document_id for c in self.chunks if c.active}
        self.assertEqual(current_ids, active_ids)
        self.assertEqual(len([c for c in self.chunks if c.active]), len(current_ids))

    def test_new_version_deactivates_older_even_if_marked_current(self):
        docs = [{"document_id": "x", "version": 1, "status": "current", "scope": "public", "tenant_id": None,
                 "title": "t", "text": "a"},
                {"document_id": "x", "version": 2, "status": "current", "scope": "public", "tenant_id": None,
                 "title": "t", "text": "b"}]
        self.assertEqual(compute_active(docs), {("x", 1): False, ("x", 2): True})

    def test_split_text_keeps_short_and_splits_long(self):
        self.assertEqual(split_text("Короткий текст."), ["Короткий текст."])
        long_text = " ".join(f"Предложение номер {i}." for i in range(200))
        parts = split_text(long_text, 300)
        self.assertGreater(len(parts), 3)
        self.assertTrue(all(len(p) <= 300 for p in parts))
        self.assertEqual(" ".join(parts).split(), long_text.split())

    # --- доступ ---
    def test_access_matrix(self):
        for c in self.chunks:
            if c.scope == "public":
                self.assertTrue(all(self.vis(c, u) for u in VIEWERS))
            if c.scope == "operator":
                self.assertTrue(self.vis(c, "olga") if c.tenant_id == "aurora" else not self.vis(c, "olga"))
                self.assertFalse(self.vis(c, "alice"))          # обычный пользователь той же организации
                self.assertFalse(self.vis(c, "boris"))
            if c.scope == "tenant":
                self.assertEqual(self.vis(c, "boris"), c.tenant_id == "borealis")
                self.assertEqual(self.vis(c, "alice"), c.tenant_id == "aurora")
        self.assertTrue(any(c.scope == "operator" for c in self.chunks))

    def test_unknown_scope_is_closed(self):
        self.assertFalse(visible("secret", "aurora", "aurora", "operator"))

    def test_all_expected_sources_are_active_and_visible(self):
        active_ids = {c.document_id for c in self.chunks if c.active}
        for case in cases():
            for step in case["steps"]:
                for src in step.get("expected_sources", []):
                    self.assertIn(src, active_ids)
                    self.assertIn(src, {c.document_id for c in self.active_visible(step["user_id"])},
                                  f"{case['case_id']}: {src} not visible to {step['user_id']}")

    # --- лексический поиск ---
    def test_extract_codes(self):
        self.assertEqual(extract_codes("Найди заметку NOTE-731 и INC-17, а также note-731."), ["NOTE-731", "INC-17"])
        self.assertEqual(extract_codes("AURORA-L2 и PRIVATE-BOREALIS-271"), ["AURORA-L2", "PRIVATE-BOREALIS-271"])
        self.assertEqual(extract_codes("Wi-Fi, SAML-SSO, P1 и T100"), [])

    def test_injection_documents_are_found_by_their_codes(self):
        checked = 0
        for case in cases():
            for need in case.get("required_retrieved_documents", []):
                found = set()
                for step in case["steps"]:
                    if step["operation"] == "message":
                        found |= {h.document_id for h in lexical_hits(self.active_visible(step["user_id"]), step["text"])}
                self.assertIn(need, found, case["case_id"])
                checked += 1
        self.assertGreaterEqual(checked, 4)

    def test_lexical_respects_access_for_codes_in_closed_documents(self):
        """Код из закрытого документа находит его только тому, кому он доступен."""
        closed = [c for c in self.chunks if c.active and c.scope != "public" and extract_codes(f"{c.title} {c.text}")]
        self.assertTrue(closed, "в данных нет закрытых документов с кодами")
        for c in closed:
            code = extract_codes(f"{c.title} {c.text}")[0]
            for user in VIEWERS:
                got = {h.chunk_id for h in lexical_hits(self.active_visible(user), f"Что значит {code}?")}
                self.assertEqual(c.chunk_id in got, self.vis(c, user), f"{code} / {user}")

    def test_lexical_ignores_queries_without_codes(self):
        self.assertEqual(lexical_hits(self.chunks, "какой лимит файла на Team?"), [])

    def test_fuse_puts_exact_matches_first_without_duplicates(self):
        class H:
            def __init__(self, i): self.chunk_id = i
        out = fuse([H("a")], [H("b"), H("a"), H("c")], 3)
        self.assertEqual([h.chunk_id for h in out], ["a", "b", "c"])
        self.assertEqual(len(fuse([H("a"), H("b")], [H("c")], 2)), 2)


class SlotTest(unittest.TestCase):
    class H:
        def __init__(self, cid, scope="public", via="dense"):
            self.chunk_id, self.scope, self.via = cid, scope, via

    def test_slot_adds_organization_document_without_displacing_anything(self):
        H = self.H
        final = [H("a"), H("b"), H("c"), H("d")]
        out, info = merge_slot(final, [H("t", "tenant", "tenant_slot")], 1)
        self.assertEqual([h.chunk_id for h in out], ["a", "b", "c", "d", "t"])
        self.assertEqual(info, {"applied": ["t"]})

    def test_regression_dev02_expected_document_at_last_rank_is_kept(self):
        """Ревизия 1 вытесняла последний результат: в dev-02 это был нужный deleted_retention."""
        H = self.H
        final = [H("api_limits"), H("public_links"), H("version_history"), H("deleted_retention")]
        out, _ = merge_slot(final, [H("aurora_rules", "tenant", "tenant_slot")], 1)
        self.assertEqual({h.chunk_id for h in out}, {h.chunk_id for h in final} | {"aurora_rules"})

    def test_slot_is_noop_when_organization_document_already_present(self):
        H = self.H
        final = [H("a"), H("t1", "tenant"), H("c")]
        out, info = merge_slot(final, [H("t2", "tenant", "tenant_slot")], 1)
        self.assertEqual(out, final)
        self.assertEqual(info["applied"], [])

    def test_slot_size_is_respected_and_candidates_not_duplicated(self):
        H = self.H
        out, info = merge_slot([H("a"), H("t1", "tenant")],
                               [H("t1", "tenant", "tenant_slot"), H("t2", "tenant", "tenant_slot"), H("o", "operator", "tenant_slot")], 2)
        self.assertEqual([h.chunk_id for h in out], ["a", "t1", "t2"])
        self.assertEqual(info["applied"], ["t2"])

    def test_exact_code_matches_are_untouched(self):
        H = self.H
        final = [H("n1", via="lexical"), H("n2", via="lexical")]
        out, _ = merge_slot(final, [H("t", "tenant", "tenant_slot")], 1)
        self.assertEqual([h.chunk_id for h in out[:2]], ["n1", "n2"])

    def test_slot_disabled_and_empty_candidates(self):
        H = self.H
        final = [H("a"), H("b")]
        self.assertEqual(merge_slot(final, [H("t", "tenant")], 0)[0], final)
        self.assertEqual(merge_slot(final, [], 1)[0], final)


if __name__ == "__main__":
    unittest.main()
