"""Исполнитель инструментов: контролируемые ошибки на неверные вызовы (запускается в контейнере: нужны pydantic и зависимости приложения)."""
import asyncio
import unittest

try:
    from app.tools.registry import execute_tool
    from app.tools.schemas import TOOL_ARGS, TOOL_RESULT_SHAPES
except ImportError:  # pragma: no cover
    execute_tool = None


def run(name, raw):
    return asyncio.run(execute_tool(None, name, raw, 0.0))     # проверка аргументов идёт ДО обращения к контексту


@unittest.skipIf(execute_tool is None, "нужны зависимости контейнера")
class ToolExecTest(unittest.TestCase):
    def test_unknown_tool_is_denied_without_execution(self):
        r = run("run_shell", '{"cmd": "rm -rf /"}')
        self.assertEqual(r.status, "denied_unknown_tool")

    def test_invalid_json_and_extra_fields_are_controlled_errors(self):
        self.assertEqual(run("get_account", "{not json").status, "invalid_args")
        r = run("get_account", '{"tenant_id": "borealis"}')                 # чужая организация от модели
        self.assertEqual(r.status, "invalid_args")
        self.assertNotIn("borealis", str(r.result))                        # значение входа в ответ не возвращается

    def test_ids_and_arbitrary_urls_are_rejected(self):
        self.assertEqual(run("get_ticket", '{"ticket_id": "T1; DROP TABLE tickets"}').status, "invalid_args")
        self.assertEqual(run("get_service_status", '{"service_id": "http://evil.example"}').status, "invalid_args")
        self.assertEqual(run("get_service_status", '{"service_id": "UPLOAD"}').status, "invalid_args")

    def test_new_services_from_changed_data_are_not_blocked_by_the_schema(self):
        TOOL_ARGS["get_service_status"](service_id="sync_engine")           # решает домен, а не жёсткий список в коде

    def test_create_ticket_needs_confirmation_hook(self):
        class Ctx:                                                   # минимальная заглушка контекста
            create_proposal = None
            ns = "t"
        r = asyncio.run(execute_tool(Ctx(), "create_ticket", '{"service_id": "upload", "subject": "Тема", "description": "Описание обращения", "priority": "P2"}', 0.0))
        self.assertEqual(r.status, "error")

    def test_every_tool_has_a_documented_result_shape(self):
        self.assertTrue(set(TOOL_ARGS) <= set(TOOL_RESULT_SHAPES))


if __name__ == "__main__":
    unittest.main()
