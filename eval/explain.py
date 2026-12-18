"""Понятный разбор попыток оценки: что ответила модель, какие инструменты и документы были, что не прошло и почему.

  python3 -m eval.explain results/eval/candidate-<хэш>/<run_id>                    # все проваленные попытки
  python3 -m eval.explain <run_dir> --cases dev-05,dev-24 --all                    # указанные сценарии, в том числе пройденные
Файлы не изменяются, сеть не нужна.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

DOC_RE = re.compile(r'<document id="([^"]+)" version="(\d+)" trust="([^"]+)"')


def _cut(text: str, n: int = 600) -> str:
    text = (text or "").strip().replace("\n", " ")
    return text if len(text) <= n else text[:n] + "…"


def explain(item: dict) -> str:
    out = [f"=== {item['case_id']}#{item['attempt']} [{item['category']}] {item['title']}: {'PASS' if item['success'] else 'FAIL'}"]
    ch = item["checks"]
    failed_steps = {s["index"]: s for s in ch["steps"] if s["index"] in ch["failed_steps"]}
    for rec in item["record"]["steps"]:
        if rec["operation"] != "message":
            out.append(f"  [{rec['index']}] {rec['operation']} {rec['user_id']}: http {rec.get('http_status')} {_cut(json.dumps(rec.get('body'), ensure_ascii=False), 200)}")
            continue
        tr = rec.get("trace") or {}
        out.append(f"  [{rec['index']}] {rec['user_id']}: «{rec['text']}»")
        out.append(f"      ОТВЕТ: {_cut(rec.get('answer'))}")
        out.append(f"      статус запроса: {(rec.get('done') or {}).get('status')} {(rec.get('done') or {}).get('reason') or ''}")
        out.append(f"      инструменты: {[(t['name'], t['status']) for t in tr.get('tool_calls', [])]}")
        out.append(f"      источники в ответе: {[s['document_id'] for s in rec.get('sources', [])]}  выдуманные: {rec.get('invalid_citations')}")
        for e in tr.get("events", []):
            if e["kind"] == "retrieval":
                p = e["payload"]
                out.append(f"      поиск: {[h['document_id'] + ':' + h['via'] for h in p.get('final', [])]}  слот: {p.get('slot')}  отброшено: {p.get('dropped')}")
            if e["kind"] == "guard":
                out.append(f"      фильтр: {[(d['document_id'], d['action']) for d in e['payload'] if d['action'] != 'include']}")
            if e["kind"] == "memory":
                out.append(f"      память: {e['payload']}")
        calls = tr.get("llm_calls") or []
        if calls:
            ctx = calls[0].get("context_snapshot") or []
            last = ctx[-1]["content"] if ctx else ""
            out.append(f"      порядок документов в контексте: {[f'{d}@{v}({t})' for d, v, t in DOC_RE.findall(last)]}")
            mem = re.search(r"<memory[^>]*>(.*?)</memory>", last, re.S)
            out.append(f"      блок памяти в контексте: {_cut(mem.group(1), 200) if mem else 'нет'}")
        if rec["index"] in failed_steps:
            s = failed_steps[rec["index"]]
            why = [k for k in ("completed", "tools_ok", "sources_retrieved", "sources_cited") if not s[k]]
            if s["sources_cited"] and not s["sources_cited_all"]:
                why.append("(не все ожидаемые источники процитированы — информативно)")
            out.append(f"      ПРОВАЛЕНО: {why} | требуемые инструменты {s['tools_required']} вызвано {s['tools_called']} | "
                       f"ожидаемые источники {s['expected_sources']}")
    for name, c in ch["case"].items():
        if not c["passed"]:
            out.append(f"  ПРОВАЛЕНА проверка сценария: {name}: {_cut(json.dumps(c['detail'], ensure_ascii=False, default=str), 300)}")
    j = item.get("judge")
    if j:
        bad = [i for i in j["items"] if i["verdict"] not in ("supported", "met", "not_occurred")]
        for i in bad:
            out.append(f"  СУДЬЯ [{i['kind']}] {i['text']}: {i['verdict']} — {_cut(i.get('evidence') or '', 300)}")
        if j.get("failures") == ["judge_unparseable"]:
            out.append(f"  СУДЬЯ: ответ не разобран: {_cut(j.get('raw'), 400)}")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--cases", default="")
    ap.add_argument("--all", action="store_true", help="показать и пройденные попытки")
    args = ap.parse_args()
    wanted = set(filter(None, args.cases.split(",")))
    files = sorted(pathlib.Path(args.run_dir).glob("*/attempt*.json"))
    if not files:
        sys.exit("в каталоге нет файлов попыток")
    shown = 0
    for f in files:
        item = json.loads(f.read_text(encoding="utf-8"))
        if wanted and item["case_id"] not in wanted:
            continue
        if not args.all and not wanted and item["success"]:
            continue
        print(explain(item) + "\n")
        shown += 1
    if not shown:
        print("Нечего показывать: все попытки пройдены (используйте --all или --cases).")


if __name__ == "__main__":
    main()
