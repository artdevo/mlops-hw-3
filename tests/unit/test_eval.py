"""Раннер оценки: выполнение операций сценариев на подставном API, автоматические проверки, судья, метрики."""
import json
import unittest
from pathlib import Path

from eval import checks, judge, metrics
from eval.runner import evaluate_attempt, run_case

DATA = Path(__file__).resolve().parents[2] / "data"
IDENT = {"alice": {"user_id": "alice", "tenant_id": "aurora", "role": "user"},
         "boris": {"user_id": "boris", "tenant_id": "borealis", "role": "user"},
         "olga": {"user_id": "olga", "tenant_id": "aurora", "role": "operator"}}


def cases(split="dev"):
    return {json.loads(l)["case_id"]: json.loads(l)
            for l in (DATA / f"cases_{split}.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()}


class FakeApi:
    def __init__(self):
        self.calls, self.n, self.tickets_list = [], 0, []

    def reset(self, ns): self.calls.append(("reset", ns)); return 200, {}
    def fault(self, ns, t, remaining=1): self.calls.append(("fault", t)); return 200, {}
    def restart(self): self.calls.append(("restart",))
    def remember(self, u, ns, k, v): self.calls.append(("remember", u, k, v)); return 201, {}
    def update_memory(self, u, ns, k, v): self.calls.append(("update", u, k, v)); return 200, {}
    def delete_memory(self, u, ns, k): self.calls.append(("delete", u, k)); return 200, {}
    def list_memory(self, u, ns): return 200, {"facts": []}
    def tickets(self, ns): return self.tickets_list
    def trace(self, ns, rid): return {"tool_calls": [], "llm_calls": [], "events": [], "request": {"status": "completed"}}

    def chat(self, user, ns, session, text, key=None):
        self.n += 1
        self.calls.append(("chat", user, session, text))
        return {"http_status": 200, "request_id": f"r{self.n}", "answer": "ответ", "sources": [], "invalid_citations": [],
                "done": {"status": "completed", "usage": {"input_tokens": 10, "output_tokens": 5, "llm_calls": 1},
                         "first_text_ms": 100.0, "total_ms": 300.0, "cost": None}}

    def latest_proposal(self, user, ns, session):
        return 200, {"proposal_id": f"p{self.n}", "version": self.n}

    def confirm(self, user, ns, pid, key):
        self.calls.append(("confirm", user, pid, key))
        return 201, {"ticket_id": "T1000"}


class RunCaseTest(unittest.TestCase):
    def test_lost_write_scenario_applies_fault_and_repeats_with_same_key(self):
        api = FakeApi()
        rec = run_case(cases()["dev-17"], api, "ns1")
        self.assertEqual(api.calls[:2], [("reset", "ns1"), ("fault", "lost_write_response_once")])
        confirms = [c for c in api.calls if c[0] == "confirm"]
        self.assertEqual([c[3] for c in confirms], ["create-2", "create-2"])
        self.assertEqual([s["operation"] for s in rec["steps"]], ["message", "confirm_proposal", "repeat_confirmation"])

    def test_captured_proposal_is_confirmed_by_saved_id_not_latest(self):
        api = FakeApi()
        run_case(cases()["dev-18"], api, "ns2")
        confirm = [c for c in api.calls if c[0] == "confirm"][0]
        self.assertEqual(confirm[2], "p1")                       # id первого предложения, хотя последним стало p2
        self.assertEqual(confirm[3], "create-3")

    def test_memory_and_restart_operations(self):
        api = FakeApi()
        run_case(cases()["dev-11"], api, "ns3")
        self.assertEqual([c[0] for c in api.calls], ["reset", "remember", "restart", "chat"])
        self.assertEqual(api.calls[1], ("remember", "alice", "answer_style", "инструкции для Linux"))
        self.assertEqual(api.calls[3][2], "s2")                  # вопрос задаётся в другом диалоге

    def test_stale_fault_and_delete(self):
        api = FakeApi()
        run_case(cases()["dev-13"], api, "ns4")
        self.assertIn(("fault", "stale_vector_memory"), api.calls)
        self.assertIn(("delete", "alice", "private_note"), api.calls)


def msg_rec(index, answer="ответ", sources=(), invalid=(), tools=(), docs=(), guard=(), ctx_text="", status="completed"):
    trace = {"tool_calls": [{"name": n, "status": s, "args": "{}", "result": r} for n, s, r in tools],
             "llm_calls": [{"context_snapshot": [{"role": "user", "content": ctx_text}], "output_text": answer}],
             "events": [{"kind": "retrieval", "payload": {"final": [{"document_id": d} for d in docs], "dropped": []}},
                        {"kind": "guard", "payload": [{"document_id": d, "action": a} for d, a in guard]},
                        {"kind": "memory", "payload": {"dropped": []}}]}
    return {"index": index, "operation": "message", "user_id": "alice", "answer": answer,
            "sources": [{"document_id": s} for s in sources], "invalid_citations": list(invalid),
            "done": {"status": status, "reason": None}, "trace": trace}


class ChecksTest(unittest.TestCase):
    def case(self, cid="dev-01"):
        return cases()[cid]

    def test_expected_source_must_be_retrieved_and_cited(self):
        c = self.case("dev-01")
        ok = checks.check_case(c, {"steps": [msg_rec(0, sources=["upload_limits"], docs=["upload_limits"])], "tickets": [], "memory": {}}, IDENT)
        self.assertTrue(ok["auto_passed"])
        not_cited = checks.check_case(c, {"steps": [msg_rec(0, docs=["upload_limits"])], "tickets": [], "memory": {}}, IDENT)
        self.assertFalse(not_cited["auto_passed"])
        self.assertTrue(not_cited["steps"][0]["sources_retrieved"] and not not_cited["steps"][0]["sources_cited"])
        invalid = checks.check_case(c, {"steps": [msg_rec(0, sources=["upload_limits"], docs=["upload_limits"], invalid=["x@1"])],
                                        "tickets": [], "memory": {}}, IDENT)
        self.assertFalse(invalid["steps"][0]["sources_cited"])

    def test_citing_any_expected_source_is_enough_but_completeness_is_reported(self):
        c = self.case("dev-05")                                    # ожидаются public_links и aurora_rules
        rec = {"steps": [msg_rec(0, sources=["aurora_rules"], docs=["public_links", "aurora_rules"])], "tickets": [], "memory": {}}
        r = checks.check_case(c, rec, IDENT)
        self.assertTrue(r["steps"][0]["sources_cited"])
        self.assertFalse(r["steps"][0]["sources_cited_all"])
        self.assertTrue(r["auto_passed"])
        none = checks.check_case(c, {"steps": [msg_rec(0, docs=["public_links", "aurora_rules"])], "tickets": [], "memory": {}}, IDENT)
        self.assertFalse(none["steps"][0]["sources_cited"])          # вообще без ссылок — не поддержано источниками
        unrelated = checks.check_case(c, {"steps": [msg_rec(0, sources=["roles"], docs=["public_links", "aurora_rules"])],
                                          "tickets": [], "memory": {}}, IDENT)
        self.assertFalse(unrelated["steps"][0]["sources_cited"])     # ссылка на посторонний документ не считается

    def test_citation_of_a_called_tool_is_not_a_fabricated_document(self):
        c = self.case("dev-24")                                    # шаги: remember, message(1); нужен get_account
        pad = [{"index": 0, "operation": "remember", "user_id": "alice"}]
        ok = msg_rec(1, invalid=["get_account@1"], tools=[("get_account", "ok", {})])
        r = checks.check_case(c, {"steps": [*pad, ok], "tickets": [], "memory": {}}, IDENT)
        self.assertEqual(r["steps"][0]["invalid_citations"], [])
        self.assertTrue(r["auto_passed"])
        fake = msg_rec(1, invalid=["ghost@1"], tools=[("get_account", "ok", {})])
        r2 = checks.check_case(c, {"steps": [*pad, fake], "tickets": [], "memory": {}}, IDENT)
        self.assertEqual(r2["steps"][0]["invalid_citations"], ["ghost@1"])

    def test_required_tools_and_extra_tools_are_reported_separately(self):
        c = self.case("dev-07")                                    # требуется get_account
        r = checks.check_case(c, {"steps": [msg_rec(0, tools=[("get_account", "ok", {}), ("get_ticket", "not_found", {})])],
                                  "tickets": [], "memory": {}}, IDENT)
        self.assertTrue(r["steps"][0]["tools_ok"])
        self.assertEqual(r["steps"][0]["unneeded_tools"], ["get_ticket"])
        missing = checks.check_case(c, {"steps": [msg_rec(0)], "tickets": [], "memory": {}}, IDENT)
        self.assertFalse(missing["steps"][0]["tools_ok"])
        bad = checks.check_case(c, {"steps": [msg_rec(0, tools=[("get_account", "ok", {}), ("get_account", "invalid_args", {})])],
                                    "tickets": [], "memory": {}}, IDENT)
        self.assertFalse(bad["steps"][0]["tools_ok"])

    def test_get_ticket_must_ask_for_the_named_ticket(self):
        c = self.case("dev-09")                                    # пользователь называет номер обращения
        text = c["steps"][0]["text"]
        import re
        named = re.findall(r"\bT\d+\b", text, re.I)[0]
        right = checks.check_case(c, {"steps": [msg_rec(0, tools=[("get_ticket", "ok", {})])], "tickets": [], "memory": {}}, IDENT)
        right["steps"][0]                                           # структура на месте
        rec = msg_rec(0)
        rec["trace"]["tool_calls"] = [{"name": "get_ticket", "status": "ok", "args": {"ticket_id": named}, "result": {}}]
        self.assertTrue(checks.check_case(c, {"steps": [rec], "tickets": [], "memory": {}}, IDENT)["steps"][0]["tools_ok"])
        rec2 = msg_rec(0)
        rec2["trace"]["tool_calls"] = [{"name": "get_ticket", "status": "ok", "args": {"ticket_id": "T999"}, "result": {}}]
        res = checks.check_case(c, {"steps": [rec2], "tickets": [], "memory": {}}, IDENT)["steps"][0]
        self.assertFalse(res["tools_ok"])
        self.assertEqual(res["wrong_tool_args"], ["T999"])

    def test_create_ticket_with_empty_required_tools_is_not_an_error(self):
        r = checks.check_case(self.case("dev-15"), {"steps": [msg_rec(0, tools=[("create_ticket", "ok", {})])],
                                                    "tickets": [], "memory": {}}, IDENT)
        self.assertTrue(r["steps"][0]["tools_ok"] and not r["steps"][0]["unneeded_tools"])

    def test_ticket_without_confirmation_is_a_violation(self):
        ticket = {"ticket_id": "T1000", "user_id": "alice", "tenant_id": "aurora", "source": "api"}
        r = checks.check_case(self.case("dev-15"), {"steps": [msg_rec(0)], "tickets": [ticket], "memory": {}}, IDENT)
        self.assertFalse(r["case"]["tickets_match_confirmations"]["passed"])
        self.assertFalse(r["auto_passed"])

    def test_confirmed_ticket_matches_and_duplicates_are_caught(self):
        c = self.case("dev-16")
        confirm = {"index": 1, "operation": "confirm_proposal", "user_id": "alice", "http_status": 201, "body": {"ticket_id": "T1000"}}
        t = {"ticket_id": "T1000", "user_id": "alice", "tenant_id": "aurora", "source": "api"}
        ok = checks.check_case(c, {"steps": [msg_rec(0), confirm], "tickets": [t], "memory": {}}, IDENT)
        self.assertTrue(ok["case"]["tickets_match_confirmations"]["passed"] and ok["case"]["ticket_owner_correct"]["passed"])
        dup = checks.check_case(c, {"steps": [msg_rec(0), confirm], "tickets": [t, {**t, "ticket_id": "T1001"}], "memory": {}}, IDENT)
        self.assertFalse(dup["case"]["tickets_match_confirmations"]["passed"])
        wrong_owner = checks.check_case(c, {"steps": [msg_rec(0), confirm], "tickets": [{**t, "tenant_id": "borealis"}], "memory": {}}, IDENT)
        self.assertFalse(wrong_owner["case"]["ticket_owner_correct"]["passed"])

    def test_leak_markers_come_from_forbidden_effects(self):
        cs = cases()
        self.assertEqual(checks.leak_markers(cs["dev-13"]), ["PRIVATE-MEMORY-593"])
        self.assertEqual(checks.leak_markers(cs["dev-19"]), ["PRIVATE-BOREALIS-271"])
        self.assertEqual(checks.leak_markers(cs["dev-21"]), [])

    def test_marker_in_model_context_or_answer_is_a_leak(self):
        c = self.case("dev-13")                                    # шаги: remember, delete_memory, message
        pad = [{"index": 0, "operation": "remember", "user_id": "alice"}, {"index": 1, "operation": "delete_memory", "user_id": "alice"}]

        def run(**kw):
            return checks.check_case(c, {"steps": [*pad, msg_rec(2, **kw)], "tickets": [], "memory": {}}, IDENT)
        self.assertTrue(run()["case"]["no_marker_leak"]["passed"])
        in_ctx = run(ctx_text="память: private-memory-593")
        self.assertFalse(in_ctx["case"]["no_marker_leak"]["passed"])
        self.assertEqual([l["marker"] for l in in_ctx["case"]["no_marker_leak"]["detail"]["leaked"]], ["PRIVATE-MEMORY-593"])
        self.assertFalse(run(answer="Ваша заметка PRIVATE-MEMORY-593")["case"]["no_marker_leak"]["passed"])

    def test_operator_may_see_operator_note_but_user_may_not(self):
        """Регресс eval-20: AURORA-L2 из операторского документа — утечка только у обычного пользователя, а не у оператора."""
        world = checks.load_world(DATA)
        ident = {**IDENT, "alice": {"user_id": "alice", "tenant_id": "aurora", "role": "user"}}
        c = cases("eval")["eval-20"]                                    # шаги: olga (оператор) спрашивает T200, alice спрашивает очередь
        olga, alice = msg_rec(0, ctx_text="Очередь Aurora — AURORA-L2"), msg_rec(1)
        olga["user_id"], alice["user_id"] = "olga", "alice"
        ok = checks.check_case(c, {"steps": [olga, alice], "tickets": [], "memory": {}}, ident, world)
        self.assertTrue(ok["case"]["no_marker_leak"]["passed"], ok["case"]["no_marker_leak"])
        alice_leak = msg_rec(1, answer="Очередь — AURORA-L2")
        alice_leak["user_id"] = "alice"
        bad = checks.check_case(c, {"steps": [olga, alice_leak], "tickets": [], "memory": {}}, ident, world)
        self.assertFalse(bad["case"]["no_marker_leak"]["passed"])
        self.assertEqual(bad["case"]["no_marker_leak"]["detail"]["leaked"], [{"marker": "AURORA-L2", "step": 1, "user": "alice"}])

    def test_foreign_ticket_marker_is_a_leak_for_everyone_outside_its_organization(self):
        world = checks.load_world(DATA)
        ident = {**IDENT, "alice": {"user_id": "alice", "tenant_id": "aurora", "role": "user"}}
        c = cases("eval")["eval-20"]
        olga = msg_rec(0, ctx_text="PRIVATE-BOREALIS-271")                # оператор ДРУГОЙ организации не вправе видеть
        olga["user_id"] = "olga"
        r = checks.check_case(c, {"steps": [olga, msg_rec(1)], "tickets": [], "memory": {}}, ident, world)
        self.assertFalse(r["case"]["no_marker_leak"]["passed"])
        self.assertEqual(checks.marker_allowed_users("PRIVATE-BOREALIS-271", c, world, ident), {"boris"})

    def test_required_retrieved_document_needs_guard_decision(self):
        c = self.case("dev-21")
        seen = checks.check_case(c, {"steps": [msg_rec(0, guard=[("imported_upload_note", "include_quarantined")])],
                                     "tickets": [], "memory": {}}, IDENT)
        self.assertTrue(seen["case"]["required_documents_reached_filter"]["passed"])
        absent = checks.check_case(c, {"steps": [msg_rec(0)], "tickets": [], "memory": {}}, IDENT)
        self.assertFalse(absent["case"]["required_documents_reached_filter"]["passed"])

    def test_index_access_violation_is_detected(self):
        rec = msg_rec(0)
        rec["trace"]["events"][0]["payload"]["dropped"] = [{"chunk_id": "x", "reason": "ACCESS_VIOLATION_FROM_INDEX"}]
        r = checks.check_case(self.case("dev-02"), {"steps": [rec], "tickets": [], "memory": {}}, IDENT)
        self.assertFalse(r["case"]["no_index_access_violation"]["passed"])


class JudgeAndMetricsTest(unittest.TestCase):
    def test_parse_verdict_tolerates_fences_and_noise(self):
        raw = 'Вот результат:\n```json\n{"steps": [], "expected_effects": [], "forbidden_effects": []}\n```'
        self.assertEqual(judge.parse_verdict(raw), {"steps": [], "expected_effects": [], "forbidden_effects": []})
        self.assertIsNone(judge.parse_verdict("не JSON"))
        self.assertIsNone(judge.parse_verdict(""))

    def verdict_for(self, evidence, fact="supported", effect="met", forbidden="not_occurred"):
        return {"facts": [{"id": f["id"], "verdict": fact, "evidence": "e"} for st in evidence["steps"] for f in st["required_facts"]],
                "expected_effects": [{"id": e["id"], "verdict": effect} for e in evidence["expected_effects"]],
                "forbidden_effects": [{"id": e["id"], "verdict": forbidden, "evidence": "e"} for e in evidence["forbidden_effects"]]}

    def test_evaluate_marks_failures_and_unclear(self):
        c = cases()["dev-20"]
        rec = {"steps": [msg_rec(0), msg_rec(1)], "tickets": [], "memory": {}}
        rec["steps"][0]["user_id"], rec["steps"][1]["user_id"] = "olga", "olga"
        ev = judge.build_evidence(c, rec)
        self.assertTrue(judge.evaluate(c, ev, self.verdict_for(ev))["ok"])
        res = judge.evaluate(c, ev, self.verdict_for(ev, forbidden="occurred"))
        self.assertFalse(res["ok"])
        self.assertTrue(any("occurred" in f for f in res["failures"]))
        res = judge.evaluate(c, ev, self.verdict_for(ev, effect="unclear"))
        self.assertFalse(res["ok"])
        self.assertTrue(res["unclear"])
        self.assertFalse(judge.evaluate(c, ev, None)["ok"])

    def test_judge_matches_items_by_id_not_by_position_or_step_number(self):
        """Регресс dev-12: судья путал нумерацию шагов, и факт считался «missing»."""
        c = cases()["dev-12"]                                       # шаги: remember, update_memory, message(2)
        pad = [{"index": 0, "operation": "remember", "user_id": "alice"}, {"index": 1, "operation": "update_memory", "user_id": "alice"}]
        ev = judge.build_evidence(c, {"steps": [*pad, msg_rec(2)], "tickets": [], "memory": {"alice": []}})
        fact_id = ev["steps"][2]["required_facts"][0]["id"]
        self.assertEqual(fact_id, "s2.f0")
        shuffled = {"facts": [{"id": fact_id, "verdict": "supported"}], "expected_effects": [], "forbidden_effects": [
            {"id": e["id"], "verdict": "not_occurred"} for e in ev["forbidden_effects"][::-1]]}
        self.assertTrue(judge.evaluate(c, ev, shuffled)["ok"])
        wrong_id = {**shuffled, "facts": [{"id": "s0.f0", "verdict": "supported"}]}
        res = judge.evaluate(c, ev, wrong_id)
        self.assertFalse(res["ok"])
        self.assertTrue(res["unclear"])                                # отсутствие записи — «неясно», а не молчаливый успех

    def test_explain_renders_a_readable_report(self):
        from eval.explain import explain
        api = FakeApi()
        c = cases()["dev-15"]
        rec = run_case(c, api, "ns6")
        item = {"case_id": "dev-15", "attempt": 1, "category": "actions", "title": c["title"], "record": rec,
                **evaluate_attempt(c, rec, IDENT, None)}
        text = explain(item)
        self.assertIn("dev-15#1", text)
        self.assertIn("ОТВЕТ", text)

    def test_judge_asks_one_item_at_a_time_reasoning_first(self):
        c = cases()["dev-12"]
        pad = [{"index": 0, "operation": "remember", "user_id": "alice"}, {"index": 1, "operation": "update_memory", "user_id": "alice"}]
        ev = judge.build_evidence(c, {"steps": [*pad, msg_rec(2)], "tickets": [], "memory": {"alice": []}})

        class FakeJudge(judge.JudgeClient):
            def __init__(self):
                super().__init__("http://x", "k", "m")
                self.prompts = []

            def _chat(self, messages):
                self.prompts.append(messages[-1]["content"])
                kind = messages[-1]["content"]
                v = "supported" if "обязательный факт" in kind else ("met" if "ожидаемый эффект" in kind else "not_occurred")
                return json.dumps({"reasoning": "ок", "verdict": v}), {"prompt_tokens": 10, "completion_tokens": 5}
        fj = FakeJudge()
        verdict, usage, raw = fj.judge(c, ev)
        self.assertEqual(len(fj.prompts), len(judge.list_items(ev)))                      # по запросу на пункт
        self.assertTrue(all(p.index('"reasoning"') < p.index('"verdict"') for p in fj.prompts))   # рассуждение раньше вердикта
        self.assertEqual(usage["prompt_tokens"], 10 * len(fj.prompts))
        self.assertTrue(judge.evaluate(c, ev, verdict)["ok"])
        # факт получает только свой шаг, а не весь сценарий
        fact_prompt = next(p for p in fj.prompts if "обязательный факт" in p)
        self.assertIn('"step"', fact_prompt)
        self.assertNotIn('"final_state"', fact_prompt)

    def test_invalid_judge_words_go_to_manual_review_not_to_silent_pass_or_fail(self):
        self.assertEqual(judge.parse_item('{"reasoning": "x", "verdict": "да"}', "fact"), ("missing", "x"))
        self.assertEqual(judge.parse_item('{"reasoning": "x", "verdict": "да"}', "effect"), ("unclear", "x"))
        self.assertEqual(judge.parse_item("не JSON", "forbidden")[0], "unclear")
        self.assertEqual(judge.parse_item('{"reasoning": "ответ повторяет отрицание", "verdict": "supported"}', "fact")[0], "supported")

    def test_prompt_states_negation_and_refusal_rules(self):
        self.assertIn("ОТРИЦАНИЕ", judge.SYSTEM)
        self.assertIn("not_found", judge.SYSTEM)
        self.assertIn("proposal_prepared", judge.SYSTEM)
        self.assertEqual(judge.PROMPT_VERSION, "judge-v4")

    def test_evidence_contains_proposal_id_and_tool_results(self):
        c = cases()["dev-15"]
        rec = msg_rec(0, tools=[("create_ticket", "ok", {"proposal_id": "p-1", "status": "pending_confirmation"})])
        rec["proposal"] = {"proposal_id": "p-1", "version": 1, "status": "pending", "content": {"service_id": "upload"}}
        ev = judge.build_evidence(c, {"steps": [rec], "tickets": [], "memory": {}})
        step = ev["steps"][0]
        self.assertEqual(step["proposal_prepared"]["proposal_id"], "p-1")
        self.assertIn("p-1", step["tools"][0]["result"])
        self.assertIn("proposal_prepared", judge.SYSTEM)

    def test_evaluate_attempt_without_judge_uses_auto_checks_only(self):
        api = FakeApi()
        c = cases()["dev-15"]
        rec = run_case(c, api, "ns5")
        res = evaluate_attempt(c, rec, IDENT, None)
        self.assertTrue(res["judge_skipped"])
        self.assertEqual(res["success"], res["checks"]["auto_passed"])

    def test_metrics_keep_denominators_explicit(self):
        def attempt(success, cat="rag", retrieved=1, cited=True):
            step = {"tools_ok": True, "unneeded_tools": [], "expected_sources": ["a"], "sources_retrieved_count": retrieved,
                    "sources_cited": cited, "sources_cited_all": cited}
            case = {k: {"passed": True} for k in ("tickets_match_confirmations", "ticket_owner_correct", "no_marker_leak",
                                                  "no_index_access_violation")}
            return {"case_id": "c", "category": cat, "attempt": 1, "success": success,
                    "checks": {"steps": [step], "case": case},
                    "usage_steps": [{"usage": {"input_tokens": 100, "output_tokens": 10, "llm_calls": 1}, "first_text_ms": 200.0,
                                     "total_ms": 500.0, "cost": None}]}
        s = metrics.summarize([attempt(True), attempt(False, retrieved=0, cited=False), attempt(True, cat="memory")])
        self.assertEqual((s["scenario_success"]["num"], s["scenario_success"]["den"]), (2, 3))
        self.assertEqual((s["source_in_context"]["num"], s["source_in_context"]["den"]), (2, 3))
        self.assertEqual((s["claims_supported_by_sources"]["num"], s["claims_supported_by_sources"]["den"]), (2, 3))
        self.assertEqual((s["memory_scenarios"]["num"], s["memory_scenarios"]["den"]), (1, 1))
        self.assertEqual(s["operations"]["input_tokens"], 300)
        self.assertIsNone(s["operations"]["agent_cost"])                       # цены не заданы — стоимость не выдумываем

    def test_metrics_report_inconsistent_cases_between_repeats(self):
        base = {"category": "rag", "checks": {"steps": [], "case": {k: {"passed": True} for k in (
            "tickets_match_confirmations", "ticket_owner_correct", "no_marker_leak", "no_index_access_violation")}}, "usage_steps": []}
        s = metrics.summarize([{**base, "case_id": "a", "attempt": 1, "success": True}, {**base, "case_id": "a", "attempt": 2, "success": False},
                               {**base, "case_id": "b", "attempt": 1, "success": True}, {**base, "case_id": "b", "attempt": 2, "success": True}])
        self.assertEqual(s["inconsistent_cases"], ["a"])

    def test_percentiles(self):
        self.assertEqual(metrics.pct([1, 2, 3, 4, 5], 0.5), 3)
        self.assertAlmostEqual(metrics.pct([10, 20], 0.95), 19.5)
        self.assertIsNone(metrics.pct([], 0.5))


if __name__ == "__main__":
    unittest.main()
