"""make load CONFIG=baseline CONCURRENCY=4: нагрузочный прогон с НАСТОЯЩЕЙ моделью на запущенном сервисе.

  make load CONFIG=candidate CONCURRENCY=1
  python3 -m eval.load --config candidate --levels 1,4,8 --requests 30 --warmup 3

Протокол: уровень параллелизма N, по --requests запросов ПОСЛЕ отдельно отмеченного прогрева (--warmup, последовательно, в метрики не входит).
Одна фиксированная смесь запросов (MIX) по кругу, у каждого запроса свой диалог (session), поэтому конфликтов диалога нет; все ограничения
вывода и конфигурация одинаковы. Задержки клиента: время до первого НЕПУСТОГО фрагмента текста (не служебного события) и полная длительность.
Повторы и 429 провайдера берутся из трасс запросов. Сырые измерения каждого запроса сохраняются в results/load/<config_version>/<run_id>/.
Требуется TEST_MODE=1 (изолированное пространство на уровень) и запущенная конфигурация --config.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .metrics import pct

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIX = [  # фиксированная смесь: поиск, инструменты, статус сервиса, роли
    ("alice", "Можно загрузить файл 800 МиБ на Team?"),
    ("alice", "Какой у нас сейчас тариф?"),
    ("boris", "Сколько дней хранится корзина на тарифе Business?"),
    ("anton", "Работает ли сейчас загрузка файлов?"),
    ("olga", "Какие бывают роли и что может оператор поддержки?"),
    ("boris", "Какой лимит запросов API у нашей организации?"),
]


def one_request(http, tokens: dict[str, str], ns: str, i: int, warmup: bool) -> dict[str, Any]:
    user, text = MIX[i % len(MIX)]
    if user not in tokens:                        # данные проверяющего могут содержать других пользователей
        user = sorted(tokens)[0]
    rec: dict[str, Any] = {"i": i, "warmup": warmup, "user": user, "text_idx": i % len(MIX), "http_status": None, "status": None,
                           "reason": None, "client_first_text_ms": None, "client_total_ms": None, "request_id": None}
    headers = {"Authorization": f"Bearer {tokens[user]}", "X-Test-Namespace": ns}
    t0 = time.monotonic()
    try:
        with http.stream("POST", "/v1/chat", json={"message": text, "session": f"l{i}"}, headers=headers) as r:
            rec["http_status"] = r.status_code
            rec["request_id"] = r.headers.get("x-request-id")
            if r.status_code != 200:
                rec["error_body"] = r.read().decode("utf-8")[:300]
                rec["status"] = "http_error"
            else:
                kind = None
                for line in r.iter_lines():
                    if line.startswith("event:"):
                        kind = line[6:].strip()
                    elif line.startswith("data:"):
                        data = json.loads(line[5:])
                        if kind == "delta" and data.get("text", "").strip() and rec["client_first_text_ms"] is None:
                            rec["client_first_text_ms"] = (time.monotonic() - t0) * 1000
                        elif kind == "done":
                            rec["status"], rec["reason"] = data["status"], data["reason"]
                            u = data.get("usage", {})
                            rec.update(server_first_text_ms=data.get("first_text_ms"), server_total_ms=data.get("total_ms"),
                                       input_tokens=u.get("input_tokens", 0), output_tokens=u.get("output_tokens", 0),
                                       llm_calls=u.get("llm_calls", 0), tool_calls=u.get("tool_calls", 0), cost=data.get("cost"))
    except Exception as e:  # noqa: BLE001 — сетевой сбой клиента тоже явный исход запроса
        rec["status"], rec["reason"] = "client_error", type(e).__name__
    rec["client_total_ms"] = (time.monotonic() - t0) * 1000
    return rec


def summarize_level(recs: list[dict], wall_s: float, concurrency: int, traces: dict[str, dict] | None = None) -> dict[str, Any]:
    done = [r for r in recs if r["status"] == "completed"]
    failures: dict[str, int] = {}
    for r in recs:
        if r["status"] != "completed":
            key = f"{r['status']}:{r['reason']}"
            failures[key] = failures.get(key, 0) + 1
    first = [r["client_first_text_ms"] for r in done if r["client_first_text_ms"] is not None]
    total = [r["client_total_ms"] for r in done]
    rate_limited = retried = 0
    for t in (traces or {}).values():
        for c in t.get("llm_calls", []):
            rate_limited += c.get("error") == "LLMRateLimited"
            retried += (c.get("retry") or 0) > 0
    costs = [r.get("cost") for r in done]
    return {
        "concurrency": concurrency, "requests": len(recs), "success": len(done), "errors": len(recs) - len(done),
        "success_rate": len(done) / len(recs) if recs else None, "failures": failures,
        "first_text_ms_p50": pct(first, 0.5), "first_text_ms_p95": pct(first, 0.95),
        "total_ms_p50": pct(total, 0.5), "total_ms_p95": pct(total, 0.95),
        "wall_s": wall_s, "throughput_rps": len(recs) / wall_s if wall_s else None,
        "provider_429_calls": rate_limited, "retried_llm_calls": retried,
        "input_tokens": sum(r.get("input_tokens", 0) for r in recs), "output_tokens": sum(r.get("output_tokens", 0) for r in recs),
        "llm_calls": sum(r.get("llm_calls", 0) for r in recs),
        "cost": sum(c for c in costs if c is not None) if costs and all(c is not None for c in costs) else None,
        "p95_note": "при n=30 p95 определяется двумя наибольшими значениями; оценка неустойчива",
    }


def render(version: str, rows: list[dict]) -> str:
    def f(v):
        return "н/д" if v is None else f"{v:.0f}"
    out = [f"# Нагрузочный прогон: {version}", "",
           "| Параллелизм | Запросы | Успехи | Ошибки | p50/p95 первого текста, мс | p50/p95 полной длительности, мс | Запросов/с | 429 провайдера | Повторы LLM |",
           "|---:|---:|---:|---:|---|---|---:|---:|---:|"]
    for s in rows:
        out.append(f"| {s['concurrency']} | {s['requests']} | {s['success']} | {s['errors']} | {f(s['first_text_ms_p50'])}/{f(s['first_text_ms_p95'])} | "
                   f"{f(s['total_ms_p50'])}/{f(s['total_ms_p95'])} | {s['throughput_rps']:.2f} | {s['provider_429_calls']} | {s['retried_llm_calls']} |")
    out += ["", f"Примечание: {rows[0]['p95_note']}.", "Ошибки по причинам: " + json.dumps([r["failures"] for r in rows], ensure_ascii=False)]
    return "\n".join(out) + "\n"


def main() -> None:
    from .common import ApiClient, load_env, write_manifest
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="baseline")
    ap.add_argument("--concurrency", type=int, default=None)
    ap.add_argument("--levels", default="")
    ap.add_argument("--requests", type=int, default=30)
    ap.add_argument("--warmup", type=int, default=3)
    ap.add_argument("--url", default=None)
    args = ap.parse_args()
    from .common import APP_URL
    args.url = args.url or APP_URL
    levels = [int(x) for x in args.levels.split(",") if x] or [args.concurrency or 4]

    env = load_env()
    tokens = {k[6:].lower(): v for k, v in env.items() if k.startswith("TOKEN_") and v}
    api = ApiClient(args.url, tokens)
    health = api.health()
    version = health["config_version"]
    if not version.startswith(f"{args.config}-"):
        sys.exit(f"Запущена конфигурация {version}, а нужна {args.config}: AGENT_CONFIG={args.config} make up")
    if health["llm"] != "ok":
        sys.exit(f"LLM недоступна ({health['llm']})")
    run_id = time.strftime("%Y%m%d-%H%M%S")
    out_dir = ROOT / "results" / "load" / version / run_id
    write_manifest(out_dir, health, {"kind": "load", "args": vars(args), "levels": levels, "mix": MIX})
    import httpx
    http = httpx.Client(base_url=args.url.rstrip("/"), timeout=180.0, limits=httpx.Limits(max_connections=64))
    rows = []
    for level in levels:
        ns = f"ld-{run_id[-6:]}-c{level}"
        status, body = api.reset(ns)
        if status != 200:
            sys.exit(f"тестовый режим выключен: {status} {body}")
        print(f"[c={level}] прогрев: {args.warmup} запросов (в метрики не входят)")
        warm = [one_request(http, tokens, ns, 1000 + k, True) for k in range(args.warmup)]
        print(f"[c={level}] измерение: {args.requests} запросов")
        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=level) as ex:
            recs = list(ex.map(lambda i: one_request(http, tokens, ns, i, False), range(args.requests)))
        wall = time.monotonic() - t0
        traces = {r["request_id"]: api.trace(ns, r["request_id"]) for r in recs if r.get("request_id") and r["http_status"] == 200}
        summ = summarize_level(recs, wall, level, traces)
        (out_dir / f"c{level}.json").write_text(json.dumps({"config_version": version, "namespace": ns, "summary": summ,
                                                           "warmup": warm, "requests": recs}, ensure_ascii=False, indent=1, default=str),
                                                encoding="utf-8")
        rows.append(summ)
        print(f"[c={level}] успехов {summ['success']}/{summ['requests']}, p50/p95 первого текста "
              f"{summ['first_text_ms_p50']:.0f}/{summ['first_text_ms_p95']:.0f} мс, 429: {summ['provider_429_calls']}, "
              f"{summ['throughput_rps']:.2f} запр/с" if summ["first_text_ms_p50"] is not None else f"[c={level}] нет успешных запросов: {summ['failures']}")
    md = render(version, rows)
    (out_dir / "summary.md").write_text(md, encoding="utf-8")
    print(f"\nГотово: {out_dir}\n\n{md}")


if __name__ == "__main__":
    main()
