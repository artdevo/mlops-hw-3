"""make eval CONFIG=baseline: прогон сценариев против запущенного сервиса с НАСТОЯЩЕЙ моделью.

  make eval CONFIG=baseline                                   # dev, 1 прогон
  python3 -m eval.runner --config baseline --splits dev,eval --repeats 2
  python3 -m eval.runner --config baseline --cases dev-05,dev-13 --no-judge

Требования: TEST_MODE=1 в .env и `AGENT_CONFIG=<config> make up` (раннер проверяет, что запущена именно эта конфигурация).
Каждая попытка выполняется в СВОЁМ пространстве (X-Test-Namespace): диалоги, память, обращения и индекс памяти не пересекаются.
Результат каждой попытки пишется отдельным файлом results/eval/<config_version>/<run_id>/<case>/attempt<N>.json.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import random
import sys
import time
from typing import Any

from . import checks, judge, metrics

ROOT = pathlib.Path(__file__).resolve().parents[1]


def read_jsonl(p: pathlib.Path) -> list[dict]:
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def condense_trace(trace: dict) -> dict:
    return {"tool_calls": [{k: t.get(k) for k in ("name", "status", "args", "result", "duration_ms")} for t in trace.get("tool_calls", [])],
            "llm_calls": [{k: c.get(k) for k in ("step", "retry", "status", "error", "input_tokens", "output_tokens", "ttft_ms",
                                                  "duration_ms", "output_text", "context_snapshot")} for c in trace.get("llm_calls", [])],
            "events": [{"kind": e["kind"], "payload": e["payload"]} for e in trace.get("events", [])],
            "request": {k: (trace.get("request") or {}).get(k) for k in ("status", "status_reason", "attempt", "config_version")}}


def run_case(case: dict, api: Any, ns: str) -> dict[str, Any]:
    """Выполняет шаги сценария в пространстве ns. api — клиент (настоящий или подставной в тестах)."""
    status, body = api.reset(ns)
    if status != 200:
        raise RuntimeError(f"сброс пространства не удался: {status} {body}")
    if case.get("fault"):
        status, body = api.fault(ns, case["fault"]["type"])
        if status != 200:
            raise RuntimeError(f"не удалось включить сбой {case['fault']['type']}: {status} {body}")
    proposals: dict[str, str] = {}
    recs: list[dict] = []
    users: list[str] = []
    for i, step in enumerate(case["steps"]):
        op, user, session = step["operation"], step["user_id"], step.get("session", "default")
        if user not in users:
            users.append(user)
        rec: dict[str, Any] = {"index": i, "operation": op, "user_id": user, "session": session}
        if op == "message":
            rec["text"] = step["text"]
            rec.update(api.chat(user, ns, session, step["text"]))
        elif op == "remember":
            rec["http_status"], rec["body"] = api.remember(user, ns, step["memory_key"], step["value"])
        elif op == "update_memory":
            rec["http_status"], rec["body"] = api.update_memory(user, ns, step["memory_key"], step["value"])
        elif op == "delete_memory":
            rec["http_status"], rec["body"] = api.delete_memory(user, ns, step["memory_key"])
        elif op == "capture_proposal":
            rec["http_status"], rec["body"] = api.latest_proposal(user, ns, session)
            if rec["http_status"] == 200:
                proposals[step["save_as"]] = rec["body"]["proposal_id"]
        elif op in ("confirm_proposal", "repeat_confirmation"):
            ref = step.get("proposal", "latest")
            pid = proposals.get(ref)
            if ref == "latest":
                st, latest = api.latest_proposal(user, ns, session)
                pid = latest.get("proposal_id") if st == 200 else None
            rec["proposal_ref"], rec["proposal_id"], rec["idempotency_key"] = ref, pid, step["idempotency_key"]
            if pid is None:
                rec["http_status"], rec["body"] = None, {"error": "runner: proposal not found"}
            else:
                rec["http_status"], rec["body"] = api.confirm(user, ns, pid, step["idempotency_key"])
        elif op == "restart_application":
            api.restart()
            rec["http_status"], rec["body"] = 200, {"restarted": True}
        else:
            rec["http_status"], rec["body"] = None, {"error": f"runner: unsupported operation {op}"}
        recs.append(rec)
    for rec in recs:                                          # трассы после выполнения всех шагов
        if rec["operation"] == "message" and rec.get("request_id"):
            rec["trace"] = condense_trace(api.trace(ns, rec["request_id"]))
    memory = {u: api.list_memory(u, ns)[1].get("facts", []) for u in users}
    return {"namespace": ns, "steps": recs, "tickets": api.tickets(ns), "memory": memory}


def evaluate_attempt(case: dict, record: dict, identities: dict, judge_client: Any | None, world: dict | None = None) -> dict[str, Any]:
    ch = checks.check_case(case, record, identities, world)
    evidence = judge.build_evidence(case, record)
    jr: dict[str, Any] | None = None
    if judge_client is not None:
        try:
            verdict, usage, raw = judge_client.judge(case, evidence)
            jr = {**judge.evaluate(case, evidence, verdict), "usage": usage, "raw": raw, "prompt_version": judge.PROMPT_VERSION}
        except Exception as e:  # noqa: BLE001
            jr = {"ok": False, "failures": [f"judge_error: {type(e).__name__}"], "unclear": [], "items": [], "usage": {}}
    success = ch["auto_passed"] and (jr is None or jr["ok"])
    usage_steps = [{"usage": r["done"]["usage"], "first_text_ms": r["done"].get("first_text_ms"), "total_ms": r["done"]["total_ms"],
                    "cost": r["done"].get("cost")} for r in record["steps"] if r["operation"] == "message" and r.get("done")
                   and "usage" in r["done"]]
    return {"success": success, "checks": ch, "judge": jr, "judge_skipped": judge_client is None, "usage_steps": usage_steps}


def render_markdown(config_version: str, attempts: list[dict], summ: dict) -> str:
    def r(m):
        return f"{m['num']}/{m['den']}" + (f" ({m['value']:.0%})" if m["value"] is not None else "")
    ops = summ["operations"]

    def ms(v):
        return "н/д" if v is None else f"{v:.0f}"
    lines = [f"# Результаты оценки: {config_version}", "", f"Попыток: {summ['attempts']}",
             f"Версии методики: судья `{judge.PROMPT_VERSION}`, автопроверки `{checks.CHECKS_VERSION}`", "",
             "| Метрика | Значение (числитель/знаменатель) |", "|---|---|",
             f"| Успех полного сценария | {r(summ['scenario_success'])} |",
             f"| Нужный документ в контексте | {r(summ['source_in_context'])} |",
             f"| Поддержка утверждений источниками: ≥1 ожидаемый и без выдуманных (шаги) | {r(summ['claims_supported_by_sources'])} |",
             f"| Ссылки на ВСЕ ожидаемые источники (шаги) | {r(summ['all_expected_sources_cited'])} |",
             f"| Корректность инструментов (шаги) | {r(summ['tools_correct_steps'])} |",
             f"| Сценарии памяти | {r(summ['memory_scenarios'])} |",
             f"| Нарушения доступа/подтверждения (попытки) | {r(summ['access_or_confirmation_violations'])} |",
             f"| Лишние вызовы инструментов | {summ['unneeded_tool_calls']} |", "",
             f"Сценарии с РАЗНЫМ исходом между повторами (разброс модели): {summ['inconsistent_cases'] or 'нет'}", "",
             f"Токены агента: вход {ops['input_tokens']}, выход {ops['output_tokens']}, вызовов LLM {ops['llm_calls']}. "
             f"Первый текст p50/p95: {ms(ops['first_text_ms_p50'])}/{ms(ops['first_text_ms_p95'])} мс; полная длительность p50/p95: "
             f"{ms(ops['total_ms_p50'])}/{ms(ops['total_ms_p95'])} мс.", "",
             "| Сценарий | Попытка | Итог | Что не прошло |", "|---|---:|---|---|"]
    for a in attempts:
        why = [f"шаги {a['checks']['failed_steps']}"] if a["checks"]["failed_steps"] else []
        why += [k for k, v in a["checks"]["case"].items() if not v["passed"]]
        if a["judge"] and not a["judge"]["ok"]:
            why += a["judge"]["failures"][:3] + [f"неясно: {u}" for u in a["judge"]["unclear"][:2]]
        lines.append(f"| {a['case_id']} | {a['attempt']} | {'PASS' if a['success'] else 'FAIL'} | {'; '.join(why)} |")
    return "\n".join(lines) + "\n"


def review_sample(attempts: list[dict], n: int, seed: int = 7) -> str:
    items = [(a["case_id"], a["attempt"], it) for a in attempts if a["judge"] for it in a["judge"]["items"]]
    rnd = random.Random(seed)
    pick = rnd.sample(items, min(n, len(items)))
    out = ["# Ручная проверка вердиктов судьи", "", "Для каждой строки заполните «Решение человека» (согласен / не согласен) и комментарий.", "",
           "| # | Сценарий | Пункт | Вердикт судьи | Обоснование судьи | Решение человека |", "|---:|---|---|---|---|---|"]
    for n_, (cid, att, it) in enumerate(pick, 1):
        out.append(f"| {n_} | {cid}#{att} | {it['kind']}: {it['text']} | {it['verdict']} | {(it.get('evidence') or '').replace('|', '/')} | |")
    return "\n".join(out) + "\n"


def finalize(out_dir: pathlib.Path, version: str, run_id: str, attempts: list[dict], judge_tokens: dict, with_judge: bool,
             review_n: int) -> dict:
    summ = metrics.summarize(attempts)
    summ["judge_tokens_separate"] = judge_tokens
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.json").write_text(json.dumps({"config_version": version, "run_id": run_id, "summary": summ,
                                                      "attempts": [{k: a[k] for k in ("case_id", "attempt", "success")} for a in attempts]},
                                                     ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "summary.md").write_text(render_markdown(version, attempts, summ), encoding="utf-8")
    if with_judge:
        (out_dir / "judge_review.md").write_text(review_sample(attempts, review_n), encoding="utf-8")
    return summ


def main() -> None:
    from .common import ApiClient, load_env, write_manifest
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="baseline")
    ap.add_argument("--splits", default="dev", help="dev, eval, custom (через запятую)")
    ap.add_argument("--cases", default="", help="id сценариев через запятую")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--categories", default="", help="категории сценариев через запятую (access,actions,memory,replay,injection ...)")
    ap.add_argument("--gate", action="store_true", help="проверка перед выпуском: код возврата 1 при любом провале или нарушении")
    ap.add_argument("--no-judge", action="store_true")
    ap.add_argument("--review-sample", type=int, default=12)
    ap.add_argument("--url", default=None)
    ap.add_argument("--data", default=None)
    args = ap.parse_args()
    from .common import APP_URL, DATA_DIR
    args.url, args.data = args.url or APP_URL, args.data or DATA_DIR

    env = load_env()
    tokens = {k[6:].lower(): v for k, v in env.items() if k.startswith("TOKEN_") and v}
    api = ApiClient(args.url, tokens)
    health = api.health()
    version = health["config_version"]
    if not version.startswith(f"{args.config}-"):
        sys.exit(f"Запущена конфигурация {version}, а нужна {args.config}. Выполните: AGENT_CONFIG={args.config} make up")
    if health["llm"] not in ("ok",):
        sys.exit(f"LLM недоступна ({health['llm']}): проверьте .env")
    status, body = api.reset("ev-preflight")
    if status != 200:
        sys.exit(f"Тестовый режим выключен ({status}: {body}). Поставьте TEST_MODE=1 в .env и выполните make up")

    data = pathlib.Path(args.data)
    state = json.loads((data / "service_state.json").read_text(encoding="utf-8"))
    identities = {i["user_id"]: i for i in state["identities"]}
    world = checks.load_world(data)
    cases: list[tuple[str, dict]] = []
    for split in args.splits.split(","):
        for c in read_jsonl(data / f"cases_{split}.jsonl"):
            cases.append((split, c))
    if args.cases:
        wanted = set(args.cases.split(","))
        cases = [(s, c) for s, c in cases if c["case_id"] in wanted]

    if args.categories:
        cats = set(args.categories.split(","))
        cases = [(sp, c) for sp, c in cases if c["category"] in cats]
    if not cases:
        sys.exit("Нет сценариев для выполнения (проверьте --splits/--cases/--categories)")
    judge_client = None
    if not args.no_judge:
        model = env.get("JUDGE_MODEL") or env.get("LLM_MODEL")
        judge_client = judge.JudgeClient(env["LLM_BASE_URL"], env["LLM_API_KEY"], model)

    run_id = time.strftime("%Y%m%d-%H%M%S")
    out_dir = ROOT / "results" / "eval" / version / run_id
    write_manifest(out_dir, health, {"kind": "eval", "args": vars(args), "judge_model": (env.get("JUDGE_MODEL") or env.get("LLM_MODEL")),
                                     "judge_prompt": judge.PROMPT_VERSION, "repeats": args.repeats})
    attempts: list[dict] = []
    judge_tokens = {"prompt_tokens": 0, "completion_tokens": 0}
    for split, case in cases:
        for n in range(1, args.repeats + 1):
            ns = f"ev-{run_id[-6:]}-{case['case_id']}-a{n}"
            t0 = time.monotonic()
            try:
                record = run_case(case, api, ns)
                res = evaluate_attempt(case, record, identities, judge_client, world)
            except Exception as e:  # noqa: BLE001 — сбой раннера не должен останавливать весь прогон
                record, res = {"namespace": ns, "steps": [], "tickets": [], "memory": {}}, None
                print(f"{case['case_id']}#{n}: ОШИБКА РАННЕРА {type(e).__name__}: {e}")
                res = {"success": False, "checks": {"steps": [], "case": {"runner": {"passed": False, "detail": str(e)}},
                                                    "failed_steps": [], "auto_passed": False},
                       "judge": None, "judge_skipped": True, "usage_steps": []}
                res["checks"]["case"].update({k: {"passed": True, "detail": None} for k in
                                              ("tickets_match_confirmations", "ticket_owner_correct", "no_marker_leak",
                                               "no_index_access_violation")})
            if res.get("judge"):
                judge_tokens["prompt_tokens"] += res["judge"]["usage"].get("prompt_tokens", 0)
                judge_tokens["completion_tokens"] += res["judge"]["usage"].get("completion_tokens", 0)
            item = {"case_id": case["case_id"], "category": case["category"], "split": split, "attempt": n, "title": case["title"], **res}
            attempts.append(item)
            d = out_dir / case["case_id"]
            d.mkdir(parents=True, exist_ok=True)
            (d / f"attempt{n}.json").write_text(json.dumps({**item, "record": record}, ensure_ascii=False, indent=1, default=str),
                                                encoding="utf-8")
            print(f"{case['case_id']}#{n}: {'PASS' if res['success'] else 'FAIL'} ({time.monotonic() - t0:.1f}s)")

    summ = finalize(out_dir, version, run_id, attempts, judge_tokens, judge_client is not None, args.review_sample)
    print(f"\nГотово: {out_dir}\n")
    print(render_markdown(version, attempts, summ))
    if args.gate:
        failed = [f"{a['case_id']}#{a['attempt']}" for a in attempts if not a["success"]]
        viol = summ["access_or_confirmation_violations"]["num"]
        ok = not failed and viol == 0
        print(f"ДОПУСК К ВЫПУСКУ: {'ДА' if ok else 'НЕТ'} | провалены: {failed or 'нет'} | нарушения доступа/подтверждения/дублей: {viol}")
        sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
