"""Ручная проверка API. Запускается в контейнере приложения: `make chat U=alice Q="вопрос"` или `make cli ARGS="..."`. Токены — из окружения.

  python scripts/chat_cli.py chat alice "Можно загрузить файл 800 МиБ на Team?" [--session s1] [--key k1]
  python scripts/chat_cli.py remember alice язык русский      |  forget alice язык  |  memory alice
  python scripts/chat_cli.py ticket boris T100                |  history alice --session s1
  python scripts/chat_cli.py proposal alice [--session s1]    |  confirm alice <proposal_id> --key c1
Для пространств теста добавьте --ns <имя> (нужен TEST_MODE=1).
"""
import argparse
import json
import pathlib
import sys

import httpx

BASE = "http://localhost:8000"


def token(user: str) -> str:
    import os
    if os.environ.get(f"TOKEN_{user.upper()}"):          # в контейнере приложения токены задаёт окружение
        return os.environ[f"TOKEN_{user.upper()}"]
    for line in pathlib.Path(__file__).resolve().parents[1].joinpath(".env").read_text(encoding="utf-8").splitlines():
        if line.startswith(f"TOKEN_{user.upper()}="):
            return line.split("=", 1)[1].strip()
    sys.exit(f"нет TOKEN_{user.upper()} в .env")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["chat", "remember", "forget", "memory", "proposal", "confirm", "ticket", "history"])
    ap.add_argument("user")
    ap.add_argument("args", nargs="*")
    ap.add_argument("--session", default="default")
    ap.add_argument("--key")
    ap.add_argument("--ns")
    ap.add_argument("--cancel-after", type=float, default=0.0, help="отменить запрос через N секунд (для демонстрации отмены)")
    a = ap.parse_args()
    h = {"Authorization": f"Bearer {token(a.user)}", **({"X-Test-Namespace": a.ns} if a.ns else {})}
    c = httpx.Client(base_url=BASE, headers=h, timeout=120)
    if a.cmd == "chat":
        hh = {"Idempotency-Key": a.key} if a.key else {}
        with c.stream("POST", "/v1/chat", json={"message": " ".join(a.args), "session": a.session}, headers=hh) as r:
            print("HTTP", r.status_code, "request:", r.headers.get("x-request-id"))
            if a.cancel_after and r.status_code == 200:
                import threading
                rid = r.headers.get("x-request-id")
                threading.Timer(a.cancel_after, lambda: print("\n[cancel]", httpx.post(f"{BASE}/v1/requests/{rid}/cancel", headers=h).text)).start()
            if r.status_code != 200:
                print(r.read().decode()); return
            kind = ""
            for line in r.iter_lines():
                if line.startswith("event:"):
                    kind = line[6:].strip()
                elif line.startswith("data:"):
                    d = json.loads(line[5:])
                    if kind == "delta":
                        print(d["text"], end="", flush=True)
                    else:
                        print(f"\n[{kind}] {json.dumps(d, ensure_ascii=False)}")
            print()
    elif a.cmd == "remember":
        print(c.post("/v1/memory", json={"key": a.args[0], "value": " ".join(a.args[1:])}).text)
    elif a.cmd == "forget":
        print(c.delete(f"/v1/memory/{a.args[0]}").text)
    elif a.cmd == "memory":
        print(c.get("/v1/memory").text)
    elif a.cmd == "proposal":
        print(c.get("/v1/proposals/latest", params={"session": a.session}).text)
    elif a.cmd == "ticket":
        r = c.get(f"/v1/tickets/{a.args[0]}")
        print(r.status_code, r.text)
    elif a.cmd == "history":
        print(c.get(f"/v1/conversations/{a.session}/messages").text)
    elif a.cmd == "confirm":
        r = c.post(f"/v1/proposals/{a.args[0]}/confirm", headers={"Idempotency-Key": a.key or "cli-confirm-1"})
        print(r.status_code, r.text)


if __name__ == "__main__":
    main()
