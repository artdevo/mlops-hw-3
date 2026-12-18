"""Оркестратор запроса с имитатором LLM и репозиторием в памяти: итоги, отмена, история, события SSE."""
import asyncio
import unittest
import uuid

from app.agent.loop import AgentDeps, AgentInput, ToolOutcome
from app.llm.errors import LLMServerError
from app.llm.fake import FakeProvider, Turn
from app.runner import Prepared, RequestCtx, execute_request
from app.settings import LimitsCfg, LLMCfg, PricingCfg


class MemRepo:
    def __init__(self, fail_trace=False):
        self.events, self.traces, self.finished, self.history = [], [], [], []
        self.fail_trace = fail_trace

    async def trace(self, rid, kind, payload):
        if self.fail_trace:
            raise RuntimeError("db down")
        self.traces.append((kind, payload))

    async def record_event(self, rid, ev):
        if self.fail_trace:
            raise RuntimeError("db down")
        self.events.append(ev.kind)

    async def finish(self, rid, *, conversation_id, status, reason, final, user_text, assistant_text):
        self.finished.append((status, reason))
        if status == "completed" and assistant_text is not None:
            self.history += [("user", user_text), ("assistant", assistant_text)]


def setup(turns, limits=None, execute=None, fail_prepare=False):
    sse = []
    rc = RequestCtx(uuid.uuid4(), "t", "alice", uuid.uuid4(), "вопрос", lambda k, d: sse.append((k, d)))
    provider = FakeProvider(turns)

    async def default_exec(name, args, deadline):
        return ToolOutcome("ok", {"plan": "Team"})

    async def prepare(_rc):
        if fail_prepare:
            raise RuntimeError("qdrant down")
        inp = AgentInput(messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "вопрос"}], tools=[],
                         model="m", prompt_version="v", llm=LLMCfg(max_retries=0), limits=limits or LimitsCfg(),
                         pricing=PricingCfg(), known_docs={})
        return Prepared(inp, AgentDeps(provider=provider, execute_tool=execute or default_exec), [("context", {"x": 1})])
    return rc, provider, prepare, sse


def kinds(sse):
    return [k for k, _ in sse]


class RunnerTest(unittest.IsolatedAsyncioTestCase):
    async def run_it(self, rc, prepare, repo=None, sem=None):
        repo = repo or MemRepo()
        await execute_request(rc, prepare, repo, sem or asyncio.Semaphore(2), 5.0)
        return repo

    async def test_completed_request_streams_and_saves_history(self):
        rc, _, prepare, sse = setup([Turn(text="Ответ готов.")])
        repo = await self.run_it(rc, prepare)
        self.assertEqual(repo.finished, [("completed", None)])
        self.assertEqual(repo.history, [("user", "вопрос"), ("assistant", "Ответ готов.")])
        self.assertEqual(kinds(sse)[-2:], ["done", "end"])
        self.assertIn("delta", kinds(sse))
        self.assertEqual([k for k in kinds(sse) if k == "done"], ["done"])
        self.assertEqual(dict(sse)["done"]["status"], "completed")
        self.assertEqual(repo.traces, [("context", {"x": 1})])

    async def test_tool_event_has_no_raw_result(self):
        rc, _, prepare, sse = setup([Turn(tool_calls=[("get_account", "{}")]), Turn(text="Ваш тариф Team.")])
        await self.run_it(rc, prepare)
        tool = dict(sse)["tool"]
        self.assertEqual(set(tool), {"name", "status", "duration_ms"})

    async def test_failed_request_is_not_saved_to_history(self):
        rc, _, prepare, sse = setup([Turn(text="Частично", error=LLMServerError(), error_after_text=True)])
        repo = await self.run_it(rc, prepare)
        self.assertEqual(repo.finished, [("failed", "llm_stream_interrupted")])
        self.assertEqual(repo.history, [])                                           # недописанный ответ не попал в историю
        self.assertTrue(dict(sse)["done"]["partial"])

    async def test_client_disconnect_is_recorded_as_cancelled(self):
        rc, provider, prepare, sse = setup([Turn(text="длинный ответ " * 50, delay=0.05)])
        repo = MemRepo()
        task = asyncio.create_task(execute_request(rc, prepare, repo, asyncio.Semaphore(1), 5.0))
        await asyncio.sleep(0.15)
        task.cancel()
        await task                                                                   # отмена обработана, исключение не вылетает
        self.assertEqual(repo.finished, [("cancelled", "client_disconnect")])
        self.assertEqual(repo.history, [])
        self.assertEqual(provider.closed, 1)
        self.assertEqual(kinds(sse)[-2:], ["done", "end"])

    async def test_user_cancel_reason_is_preserved(self):
        rc, _, prepare, sse = setup([Turn(text="длинный ответ " * 50, delay=0.05)])
        repo = MemRepo()
        task = asyncio.create_task(execute_request(rc, prepare, repo, asyncio.Semaphore(1), 5.0))
        await asyncio.sleep(0.1)
        rc.cancel_reason = "user_cancel"
        task.cancel()
        await task
        self.assertEqual(repo.finished, [("cancelled", "user_cancel")])

    async def test_preparation_failure_is_controlled(self):
        rc, provider, prepare, sse = setup([], fail_prepare=True)
        repo = await self.run_it(rc, prepare)
        self.assertEqual(repo.finished, [("failed", "preparation_failed")])
        self.assertEqual(provider.requests, [])
        self.assertEqual(dict(sse)["done"]["reason"], "preparation_failed")

    async def test_trace_write_failures_do_not_break_request(self):
        rc, _, prepare, sse = setup([Turn(text="ок")])
        repo = await self.run_it(rc, prepare, MemRepo(fail_trace=True))
        self.assertEqual(repo.finished, [("completed", None)])

    async def test_overload_when_queue_wait_exceeds_limit(self):
        rc, provider, prepare, sse = setup([Turn(text="ок")])
        sem = asyncio.Semaphore(1)
        await sem.acquire()                                                          # все слоты заняты
        repo = MemRepo()
        await execute_request(rc, prepare, repo, sem, 0.1)
        self.assertEqual(repo.finished, [("failed", "overloaded")])
        self.assertEqual(provider.requests, [])

    async def test_semaphore_limits_parallel_llm_calls(self):
        sem, running, peak = asyncio.Semaphore(2), 0, 0

        class Counting(FakeProvider):
            async def stream(self, req):
                nonlocal running, peak
                running += 1
                peak = max(peak, running)
                try:
                    async for ev in super().stream(req):
                        await asyncio.sleep(0.02)
                        yield ev
                finally:
                    running -= 1
        jobs = []
        for _ in range(6):
            rc, _, prepare, _sse = setup([])
            prov = Counting([Turn(text="x" * 12)])

            async def prep(_rc, prov=prov):
                p = await prepare(_rc)
                p.deps.provider = prov
                return p
            jobs.append(execute_request(rc, prep, MemRepo(), sem, 5.0))
        await asyncio.gather(*jobs)
        self.assertLessEqual(peak, 2)


if __name__ == "__main__":
    unittest.main()
