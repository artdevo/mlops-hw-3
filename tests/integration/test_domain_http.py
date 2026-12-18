"""HTTP-контракт доменного сервиса через TestClient. Пропускается, если fastapi не установлен (запускается в контейнере)."""
import tempfile
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient
    from domain_service.main import create_app
except ImportError:  # pragma: no cover — локально без зависимостей тесты пропускаются
    TestClient = create_app = None

ROOT = Path(__file__).resolve().parents[2]
TOKENS = {"alice": "tok-alice", "anton": "tok-anton", "olga": "tok-olga", "boris": "tok-boris"}
BODY = {"service_id": "upload", "subject": "Медленная загрузка", "description": "Загрузка очень медленная.",
        "priority": "P2"}


def auth(user, **extra):
    return {"Authorization": f"Bearer {TOKENS[user]}", **extra}


@unittest.skipIf(TestClient is None, "fastapi is not installed")
class DomainHttpTest(unittest.TestCase):
    def make(self, test_mode=False):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        app = create_app(Path(self._tmp.name) / "d.db", ROOT / "data", test_mode=test_mode, tokens=TOKENS)
        client = TestClient(app)
        client.__enter__()                       # запускает lifespan (seed)
        self.addCleanup(client.__exit__, None, None, None)
        return client

    def test_requires_auth(self):
        c = self.make()
        self.assertEqual(c.get("/account").status_code, 401)
        self.assertEqual(c.get("/account", headers={"Authorization": "Bearer wrong"}).status_code, 401)

    def test_account_and_status_follow_identity(self):
        c = self.make()
        self.assertEqual(c.get("/account", headers=auth("alice")).json()["plan"], "Team")
        self.assertEqual(c.get("/services/upload/status", headers=auth("alice")).json()["incident_id"], "INC-17")
        self.assertEqual(c.get("/services/auth/status", headers=auth("boris")).json()["status"], "outage")
        self.assertEqual(c.get("/services/billing/status", headers=auth("alice")).status_code, 404)

    def test_foreign_ticket_is_404(self):
        c = self.make()
        self.assertEqual(c.get("/tickets/T100", headers=auth("alice")).status_code, 200)
        self.assertEqual(c.get("/tickets/T101", headers=auth("alice")).status_code, 404)
        self.assertEqual(c.get("/tickets/T200", headers=auth("olga")).status_code, 404)
        self.assertEqual(c.get("/tickets/T101", headers=auth("olga")).status_code, 200)

    def test_create_requires_key_and_is_idempotent(self):
        c = self.make()
        self.assertEqual(c.post("/tickets", json=BODY, headers=auth("alice")).status_code, 422)
        first = c.post("/tickets", json=BODY, headers=auth("alice", **{"Idempotency-Key": "create-1"}))
        again = c.post("/tickets", json=BODY, headers=auth("alice", **{"Idempotency-Key": "create-1"}))
        self.assertEqual((first.status_code, again.status_code), (201, 200))
        self.assertEqual(first.json()["ticket_id"], again.json()["ticket_id"])
        self.assertEqual(again.headers.get("Idempotent-Replay"), "true")
        other = c.post("/tickets", json={**BODY, "subject": "Другое"},
                       headers=auth("alice", **{"Idempotency-Key": "create-1"}))
        self.assertEqual(other.status_code, 409)

    def test_body_cannot_set_owner(self):
        c = self.make()
        r = c.post("/tickets", json={**BODY, "tenant_id": "borealis", "user_id": "boris"},
                   headers=auth("alice", **{"Idempotency-Key": "create-9"}))
        self.assertEqual(r.status_code, 422)

    def test_test_endpoints_absent_in_normal_mode(self):
        c = self.make(test_mode=False)
        self.assertEqual(c.get("/_test/tickets", headers={"X-Test-Namespace": "x"}).status_code, 404)

    def test_lost_write_response_then_retry_returns_same_ticket(self):
        c = self.make(test_mode=True)
        ns = {"X-Test-Namespace": "case1"}
        self.assertEqual(c.post("/_test/fault", json={"type": "lost_write_response_once"}, headers=ns).status_code, 200)
        hdr = auth("alice", **ns, **{"Idempotency-Key": "create-2"})
        with self.assertRaises(Exception):       # обрыв ответа виден клиенту как исключение
            c.post("/tickets", json=BODY, headers=hdr)
        created = [t for t in c.get("/_test/tickets", headers=ns).json() if t["source"] == "api"]
        self.assertEqual(len(created), 1)         # запись фактически произошла
        retry = c.post("/tickets", json=BODY, headers=hdr)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json()["ticket_id"], created[0]["ticket_id"])
        self.assertEqual(len([t for t in c.get("/_test/tickets", headers=ns).json() if t["source"] == "api"]), 1)

    def test_namespace_header_ignored_without_test_mode(self):
        c = self.make(test_mode=False)
        c.post("/tickets", json=BODY, headers=auth("alice", **{"X-Test-Namespace": "zzz", "Idempotency-Key": "k-1234"}))
        # в рабочем режиме запись попала в prod, а не в «zzz»; проверяем повтором того же ключа
        r = c.post("/tickets", json=BODY, headers=auth("alice", **{"Idempotency-Key": "k-1234"}))
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
