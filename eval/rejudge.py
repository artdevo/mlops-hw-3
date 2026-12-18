"""Повторный разбор судьёй УЖЕ выполненного прогона без повторного вызова агента (экономит запросы к модели).
Нужен, когда меняется подсказка/свидетельства судьи или хочется перепроверить вердикты. Автоматические проверки тоже пересчитываются.

  python3 -m eval.rejudge results/eval/baseline-<хэш>/<run_id>            # результат -> <run_id>-rejudge-<время>
  python3 -m eval.rejudge <run_dir> --no-judge                            # только пересчитать автопроверки
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time

from . import checks, judge
from .runner import ROOT, evaluate_attempt, finalize, read_jsonl


def main() -> None:
    from .common import load_env
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--data", default=None)
    ap.add_argument("--no-judge", action="store_true")
    ap.add_argument("--review-sample", type=int, default=12)
    args = ap.parse_args()
    from .common import DATA_DIR
    src = pathlib.Path(args.run_dir)
    data = pathlib.Path(args.data or DATA_DIR)
    identities = {i["user_id"]: i for i in json.loads((data / "service_state.json").read_text(encoding="utf-8"))["identities"]}
    world = checks.load_world(data)
    env = load_env()
    client = None if args.no_judge else judge.JudgeClient(env["LLM_BASE_URL"], env["LLM_API_KEY"],
                                                          env.get("JUDGE_MODEL") or env.get("LLM_MODEL"))
    cases = {}
    for f in data.glob("cases_*.jsonl"):
        for c in read_jsonl(f):
            cases[c["case_id"]] = c
    print(f"Пересчёт: судья {judge.PROMPT_VERSION}, автопроверки {checks.CHECKS_VERSION}")
    files = sorted(src.glob("*/attempt*.json"))
    if not files:
        sys.exit(f"В {src} нет файлов попыток")
    version = src.parent.name
    out = src.parent / f"{src.name}-rejudge-{time.strftime('%H%M%S')}"
    attempts, tokens = [], {"prompt_tokens": 0, "completion_tokens": 0}
    for f in files:
        item = json.loads(f.read_text(encoding="utf-8"))
        case = cases[item["case_id"]]
        res = evaluate_attempt(case, item["record"], identities, client, world)
        if res.get("judge"):
            tokens["prompt_tokens"] += res["judge"]["usage"].get("prompt_tokens", 0)
            tokens["completion_tokens"] += res["judge"]["usage"].get("completion_tokens", 0)
        item.update(res)
        attempts.append({k: v for k, v in item.items() if k != "record"})
        d = out / item["case_id"]
        d.mkdir(parents=True, exist_ok=True)
        (d / f.name).write_text(json.dumps(item, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        print(f"{item['case_id']}#{item['attempt']}: {'PASS' if res['success'] else 'FAIL'}")
    summ = finalize(out, version, out.name, attempts, tokens, client is not None, args.review_sample)
    print(f"\nГотово: {out}")
    from .runner import render_markdown
    print(render_markdown(version, attempts, summ))


if __name__ == "__main__":
    main()
