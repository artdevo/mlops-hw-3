"""Цикл агента на имитаторе LLM: потоки, инструменты, повторы, лимиты, дедлайн, отмена. Без сети."""
import asyncio
import json
import unittest

from app.agent.loop import AgentDeps, AgentInput, ToolOutcome, run_agent
from app.llm.errors import LLMBadRequest, LLMRateLimited, LLMServerError
from app.llm.fake import FakeProvider, Turn
from app.settings import LimitsCfg, LLMCfg, PricingCfg

MSGS = [{"role": "system", "content": "sys"}, {"role": "user", "content": "вопрос"}]


def make_input(**over):
    limits = over.pop("limits", LimitsCfg())
    llm = over.pop("llm", LLMCfg(max_retries=2))
    return AgentInput(messages=list(MSGS), tools=[], model="m", prompt_version="p1", llm=llm, limits=limits,
                      pricing=over.pop("pricing", PricingCfg()), known_docs=over.pop("known_docs", {}))


async def collect(provider, inp, execute=None, sleeps=None):
    async def default_exec(name, args, deadline):
        return ToolOutcome("ok", {"echo": name})

    async def sleep(s):
        if sleeps is not None:
            sleeps.append(s)

    deps = AgentDeps(provider=provider, execute_tool=execute or default_exec, sleep=sleep)
    return [ev async for ev in run_agent(inp, deps)]


def final(events):
    return [e for e in events if e.kind == "final"][-1].data


class AgentLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_plain_answer_streams_deltas_and_reports_usage_and_cost(self):
        prov = FakeProvider([Turn(text="Лимит Team — 1024 МиБ [upload_limits@2].", usage=(100, 20))])
        inp = make_input(known_docs={"upload_limits": {"version": 2, "trust": "reference"}},
                         pricing=PricingCfg(input_per_1m_tokens=1.0, output_per_1m_tokens=2.0, currency="USD",
                                            source="test", date="2026-01-01"))
        ev = await collect(prov, inp)
        deltas = "".join(e.data["text"] for e in ev if e.kind == "delta")
        f = final(ev)
        self.assertEqual(f["status"], "completed")
        self.assertEqual(deltas, f["text"])
        self.assertGreater(len([e for e in ev if e.kind == "delta"]), 1)           # действительно потоково
        self.assertEqual((f["usage"]["input_tokens"], f["usage"]["output_tokens"]), (100, 20))
        self.assertAlmostEqual(f["cost"], (100 * 1.0 + 20 * 2.0) / 1e6)
        self.assertIsNotNone(f["first_text_ms"])
        self.assertEqual(f["sources"], [{"document_id": "upload_limits", "version": 2, "trust": "reference"}])
        self.assertEqual(f["invalid_citations"], [])

    async def test_leading_whitespace_is_not_streamed_and_not_counted_as_first_text(self):
        prov = FakeProvider([Turn(text="   \n Ответ.", chunk_size=2)])
        ev = await collect(prov, make_input())
        deltas = [e.data["text"] for e in ev if e.kind == "delta"]
        self.assertEqual("".join(deltas), "Ответ.")
        self.assertEqual(final(ev)["text"], "Ответ.")
        self.assertTrue(all(d.strip() for d in deltas[:1]))

    async def test_fabricated_or_wrong_version_citations_are_reported(self):
        prov = FakeProvider([Turn(text="См. [upload_limits@1] и [ghost@1] и [upload_limits@2].")])
        ev = await collect(prov, make_input(known_docs={"upload_limits": {"version": 2}}))
        f = final(ev)
        self.assertEqual([s["document_id"] for s in f["sources"]], ["upload_limits"])
        self.assertEqual(sorted(f["invalid_citations"]), ["ghost@1", "upload_limits@1"])

    async def test_citation_of_executed_tool_is_not_reported_as_fabricated(self):
        prov = FakeProvider([Turn(tool_calls=[("get_account", "{}")]), Turn(text="Ваш тариф Team [get_account@1] и [ghost@1].")])
        ev = await collect(prov, make_input())
        self.assertEqual(final(ev)["invalid_citations"], ["ghost@1"])

    async def test_missing_usage_is_estimated_and_marked(self):
        ev = await collect(FakeProvider([Turn(text="ответ", usage=None)]), make_input())
        f = final(ev)
        self.assertTrue(f["usage"]["estimated"])
        self.assertTrue([e for e in ev if e.kind == "llm_call"][0].data["tokens_estimated"])
        self.assertEqual(f["cost_note"], "pricing_not_configured")

    async def test_tool_call_then_answer_builds_correct_message_sequence(self):
        prov = FakeProvider([Turn(tool_calls=[("get_account", "{}")]), Turn(text="Ваш тариф Team.")])

        async def execute(name, args, deadline):
            return ToolOutcome("ok", {"plan": "Team"})
        ev = await collect(prov, make_input(), execute)
        self.assertEqual(final(ev)["status"], "completed")
        tool_ev = [e for e in ev if e.kind == "tool"][0].data
        self.assertEqual((tool_ev["name"], tool_ev["status"]), ("get_account", "ok"))
        second = prov.requests[1].messages
        self.assertEqual([m["role"] for m in second][-2:], ["assistant", "tool"])
        self.assertEqual(second[-2]["tool_calls"][0]["function"]["name"], "get_account")
        self.assertEqual(second[-1]["tool_call_id"], second[-2]["tool_calls"][0]["id"])
        self.assertEqual(json.loads(second[-1]["content"]), {"plan": "Team"})

    async def test_retries_on_429_respecting_retry_after_then_succeeds(self):
        prov = FakeProvider([Turn(error=LLMRateLimited(2.0)), Turn(error=LLMServerError()), Turn(text="ок")])
        sleeps = []
        ev = await collect(prov, make_input(), sleeps=sleeps)
        self.assertEqual(final(ev)["status"], "completed")
        self.assertEqual(sleeps, [2.0, 1.0])                                        # Retry-After, затем backoff
        calls = [e.data for e in ev if e.kind == "llm_call"]
        self.assertEqual([c["status"] for c in calls], ["error", "error", "ok"])
        self.assertEqual([c["retry"] for c in calls], [0, 1, 2])

    async def test_retries_exhausted_fails_with_reason(self):
        prov = FakeProvider([Turn(error=LLMServerError())] * 3)
        f = final(await collect(prov, make_input(llm=LLMCfg(max_retries=2)), sleeps=[]))
        self.assertEqual((f["status"], f["reason"]), ("failed", "llm_unavailable"))

    async def test_non_retryable_error_is_not_retried(self):
        prov = FakeProvider([Turn(error=LLMBadRequest("HTTP 400"))])
        f = final(await collect(prov, make_input(), sleeps=[]))
        self.assertEqual((f["status"], f["reason"]), ("failed", "llm_bad_request"))
        self.assertEqual(len(prov.requests), 1)

    async def test_interrupted_stream_is_not_retried_and_marked_partial(self):
        prov = FakeProvider([Turn(text="Частичный отв", error=LLMServerError(), error_after_text=True)])
        ev = await collect(prov, make_input(), sleeps=[])
        f = final(ev)
        self.assertEqual((f["status"], f["reason"], f["partial"]), ("failed", "llm_stream_interrupted", True))
        self.assertEqual(len(prov.requests), 1)                                      # повтора и склейки нет

    async def test_deadline_stops_slow_model(self):
        prov = FakeProvider([Turn(text="медленный ответ" * 5, delay=0.2)] * 3)
        inp = make_input(limits=LimitsCfg(request_deadline_s=0.3), llm=LLMCfg(max_retries=5))
        f = final(await collect(prov, inp))
        self.assertEqual((f["status"], f["reason"]), ("failed", "deadline"))
        self.assertTrue(f["partial"])                                                # часть текста уже была отправлена
        self.assertEqual(len(prov.requests), 1)                                      # после дедлайна повторов нет

    async def test_max_steps_limit(self):
        prov = FakeProvider([Turn(tool_calls=[("get_ticket", json.dumps({"ticket_id": f"T{i}"}))]) for i in range(10)])
        f = final(await collect(prov, make_input(limits=LimitsCfg(max_steps=3, max_tool_calls=99))))
        self.assertEqual((f["status"], f["reason"]), ("failed", "limit_steps"))
        self.assertEqual(f["usage"]["llm_calls"], 3)

    async def test_max_tool_calls_limit_stops_before_executing_extra_call(self):
        executed = []

        async def execute(name, args, deadline):
            executed.append(args)
            return ToolOutcome("ok", {})
        prov = FakeProvider([Turn(tool_calls=[("get_ticket", json.dumps({"ticket_id": f"T{i}"})) for i in range(5)])])
        f = final(await collect(prov, make_input(limits=LimitsCfg(max_tool_calls=2)), execute))
        self.assertEqual((f["status"], f["reason"]), ("failed", "limit_tool_calls"))
        self.assertEqual(len(executed), 2)

    async def test_identical_calls_are_blocked_after_limit(self):
        executed = []

        async def execute(name, args, deadline):
            executed.append(args)
            return ToolOutcome("ok", {"x": 1})
        same = ("get_account", "{ }")
        prov = FakeProvider([Turn(tool_calls=[same]), Turn(tool_calls=[("get_account", "{}")]),
                             Turn(tool_calls=[same]), Turn(text="готово")])
        ev = await collect(prov, make_input(limits=LimitsCfg(max_identical_calls=2)), execute)
        statuses = [e.data["status"] for e in ev if e.kind == "tool"]
        self.assertEqual(statuses, ["ok", "ok", "blocked_repeat"])                  # "{ }" и "{}" — один и тот же вызов
        self.assertEqual(len(executed), 2)
        self.assertEqual(final(ev)["status"], "completed")

    async def test_input_too_large_never_calls_llm(self):
        prov = FakeProvider([])
        inp = make_input(limits=LimitsCfg(max_input_chars=5))
        f = final(await collect(prov, inp))
        self.assertEqual((f["status"], f["reason"]), ("failed", "limit_input_size"))
        self.assertEqual(prov.requests, [])

    async def test_tool_exception_becomes_controlled_error_result(self):
        async def execute(name, args, deadline):
            raise RuntimeError("boom with secret-token")
        prov = FakeProvider([Turn(tool_calls=[("get_account", "{}")]), Turn(text="Не смог проверить.")])
        ev = await collect(prov, make_input(), execute)
        tool = [e for e in ev if e.kind == "tool"][0].data
        self.assertEqual(tool["status"], "error")
        self.assertNotIn("secret-token", json.dumps(tool["result"]))              # текст исключения наружу не уходит
        self.assertEqual(final(ev)["status"], "completed")

    async def test_cancellation_closes_provider_stream(self):
        prov = FakeProvider([Turn(text="длинный ответ " * 50, delay=0.05)])
        deps = AgentDeps(provider=prov, execute_tool=lambda *a: None)

        async def consume():
            async for _ in run_agent(make_input(), deps):
                pass
        task = asyncio.create_task(consume())
        await asyncio.sleep(0.15)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(prov.closed, 1)


if __name__ == "__main__":
    unittest.main()
