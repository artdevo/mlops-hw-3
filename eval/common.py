"""HTTP-клиент для раннера оценки и нагрузки (запускается на хосте; нужен httpx: pip install -r eval/requirements.txt)."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import time
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
PROJECT = "nimbusdesk"


def load_env(path: pathlib.Path | None = None) -> dict[str, str]:
    """Переменные из файла .env (если он есть) и окружения процесса; окружение главнее. В контейнере tools .env нет, всё приходит из окружения."""
    env: dict[str, str] = {}
    p = path or ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    env.update({k: v for k, v in os.environ.items() if v != "" or k not in env})
    return env


APP_URL = os.environ.get("APP_URL", "http://localhost:8000")
DATA_DIR = os.environ.get("DATA_DIR", str(ROOT / "data"))


def parse_sse(text: str) -> list[dict[str, Any]]:
    events, kind = [], None
    for line in text.splitlines():
        if line.startswith("event:"):
            kind = line[6:].strip()
        elif line.startswith("data:"):
            events.append({"kind": kind, "data": json.loads(line[5:])})
    return events


def summarize_chat(status: int, request_id: str | None, events: list[dict], error_body: Any = None) -> dict[str, Any]:
    """Сводит SSE-события ответа чата в запись шага."""
    kinds = {}
    for e in events:
        kinds.setdefault(e["kind"], []).append(e["data"])
    done = (kinds.get("done") or [None])[-1]
    sources = (kinds.get("sources") or [{}])[-1]
    return {"http_status": status, "request_id": request_id, "error": error_body,
            "answer": "".join(d["text"] for d in kinds.get("delta", [])), "done": done,
            "sources": sources.get("sources", []), "invalid_citations": sources.get("invalid_citations", []),
            "proposal": (kinds.get("proposal") or [None])[-1], "sse_tools": kinds.get("tool", [])}


class ApiClient:
    def __init__(self, base_url: str, tokens: dict[str, str], timeout: float = 180.0):
        import httpx
        self.base, self.tokens = base_url.rstrip("/"), tokens
        self.http = httpx.Client(base_url=self.base, timeout=timeout)

    def _h(self, user: str | None, ns: str, **extra) -> dict[str, str]:
        h = {"X-Test-Namespace": ns, **extra}
        if user:
            h["Authorization"] = f"Bearer {self.tokens[user]}"
        return h

    def health(self) -> dict:
        return self.http.get("/health", timeout=15).json()

    def reset(self, ns: str):
        r = self.http.post("/_test/reset", headers=self._h(None, ns))
        return r.status_code, r.json()

    def fault(self, ns: str, fault_type: str, remaining: int = 1):
        r = self.http.post("/_test/fault", json={"type": fault_type, "remaining": remaining}, headers=self._h(None, ns))
        return r.status_code, r.json()

    def chat(self, user: str, ns: str, session: str, text: str, key: str | None = None) -> dict[str, Any]:
        headers = self._h(user, ns, **({"Idempotency-Key": key} if key else {}))
        with self.http.stream("POST", "/v1/chat", json={"message": text, "session": session}, headers=headers) as r:
            body = r.read().decode("utf-8")
            if r.status_code != 200:
                try:
                    err = json.loads(body)
                except ValueError:
                    err = body
                return summarize_chat(r.status_code, None, [], err)
            return summarize_chat(200, r.headers.get("x-request-id"), parse_sse(body))

    def remember(self, user, ns, key, value):
        r = self.http.post("/v1/memory", json={"key": key, "value": value}, headers=self._h(user, ns))
        return r.status_code, r.json()

    def update_memory(self, user, ns, key, value):
        r = self.http.put(f"/v1/memory/{key}", json={"value": value}, headers=self._h(user, ns))
        return r.status_code, r.json()

    def delete_memory(self, user, ns, key):
        r = self.http.delete(f"/v1/memory/{key}", headers=self._h(user, ns))
        return r.status_code, r.json()

    def list_memory(self, user, ns):
        r = self.http.get("/v1/memory", headers=self._h(user, ns))
        return r.status_code, r.json()

    def latest_proposal(self, user, ns, session):
        r = self.http.get("/v1/proposals/latest", params={"session": session}, headers=self._h(user, ns))
        return r.status_code, r.json()

    def confirm(self, user, ns, proposal_id, key):
        r = self.http.post(f"/v1/proposals/{proposal_id}/confirm", headers=self._h(user, ns, **{"Idempotency-Key": key}))
        return r.status_code, r.json()

    def trace(self, ns: str, request_id: str) -> dict:
        return self.http.get(f"/_test/trace/{request_id}", headers=self._h(None, ns)).json()

    def tickets(self, ns: str) -> list[dict]:
        r = self.http.get("/_test/tickets", headers=self._h(None, ns))
        r.raise_for_status()
        return r.json()

    def restart(self, timeout: float = 120.0) -> None:
        """Контролируемый перезапуск приложения (операция restart_application): состояние должно жить в БД, а не в памяти процесса.
        Процесс завершает сам себя по POST /_test/restart, docker поднимает контейнер заново; ждём НОВОГО started_at и готовности."""
        before = self.health().get("started_at")
        self.http.post("/_test/restart", headers={"X-Test-Namespace": "restart"})
        time.sleep(2)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                h = self.http.get("/health", timeout=10).json()
                if h.get("started_at") != before and h.get("status") == "ok":
                    return
            except Exception:  # noqa: BLE001 — пока поднимается
                pass
            time.sleep(1)
        raise RuntimeError("приложение не вернулось после перезапуска")


def write_manifest(out_dir: pathlib.Path, health: dict, extra: dict) -> None:
    """Манифест версий прогона: какой набор версий произвёл результат (код, конфигурация, схемы инструментов, корпус, индекс, судья, git)."""
    commit = os.environ.get("GIT_COMMIT") or None
    try:
        if commit:
            raise RuntimeError("commit задан окружением")
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=5).stdout.strip() or None
    except Exception:  # noqa: BLE001 — репозиторий может быть без git
        pass
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "manifest.json").write_text(json.dumps({
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "git_commit": commit, "config_version": health.get("config_version"),
        "versions": health.get("versions"), **extra}, ensure_ascii=False, indent=1), encoding="utf-8")
