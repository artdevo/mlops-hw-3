"""Экспорт выбранных трасс из результатов оценки (файлы попыток содержат полные трассы: вызовы LLM со снимками контекста,
инструменты, события поиска и фильтра). Сеть не нужна.

  python3 -m eval.export_traces results/eval/<версия>/<run_id> --cases dev-01,dev-08,dev-19 [--out results/traces]
Идентификатор трассы в Jaeger равен request_id (uuid без дефисов): http://localhost:16686/trace/<request_id без дефисов>.
"""
import argparse
import json
import pathlib
import sys


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--cases", required=True)
    ap.add_argument("--out", default="results/traces")
    args = ap.parse_args()
    wanted = set(args.cases.split(","))
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    n = 0
    for f in sorted(pathlib.Path(args.run_dir).glob("*/attempt*.json")):
        item = json.loads(f.read_text(encoding="utf-8"))
        if item["case_id"] not in wanted:
            continue
        for rec in item["record"]["steps"]:
            if rec["operation"] == "message" and rec.get("request_id"):
                rid = rec["request_id"]
                path = out / f"{item['case_id']}_a{item['attempt']}_{rid}.json"
                path.write_text(json.dumps({
                    "case_id": item["case_id"], "attempt": item["attempt"], "namespace": item["record"]["namespace"], "request_id": rid,
                    "jaeger_trace_id": rid.replace("-", ""), "question": rec["text"], "answer": rec.get("answer"), "done": rec.get("done"),
                    "sources": rec.get("sources"), "trace": rec.get("trace")}, ensure_ascii=False, indent=1), encoding="utf-8")
                print("->", path)
                n += 1
    if not n:
        sys.exit("Подходящих трасс не найдено")


if __name__ == "__main__":
    main()
