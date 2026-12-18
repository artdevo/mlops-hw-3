"""Быстрая проверка поиска на сценариях (без LLM). Запрос = текст шага пользователя, личность из service_state.json.
Реальный агент будет формулировать запрос сам, поэтому это нижняя оценка и инструмент отладки, а не итоговая метрика.

  python -m scripts.check_retrieval                       # dev, режимы dense и hybrid (--splits dev,eval — добавить eval)
  python -m scripts.check_retrieval --user alice --query "лимит файла на Team"
"""
import argparse
import asyncio
import json
from pathlib import Path

from qdrant_client import AsyncQdrantClient

from app.db import create_pool
from app.rag.embeddings import Embedder
from app.rag.search import search
from app.settings import Env, load_agent_config


def read_jsonl(p: Path):
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


async def main() -> None:
    env = Env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=env.default_config)
    ap.add_argument("--user")
    ap.add_argument("--query")
    ap.add_argument("--k", type=int)
    ap.add_argument("--splits", default="dev", help="dev | eval | dev,eval (eval — только для итоговых сравнений)")
    args = ap.parse_args()
    cfg = load_agent_config(args.config)
    k = args.k or cfg.retrieval.top_k
    data = Path(env.data_dir)
    current = {}
    for line in (data / "knowledge.jsonl").read_text(encoding="utf-8").splitlines():
        d = json.loads(line)
        if d["status"] == "current":
            current[d["document_id"]] = max(current.get(d["document_id"], 0), d["version"])
    users = {u["user_id"]: u for u in json.loads((data / "service_state.json").read_text(encoding="utf-8"))["identities"]}

    pool = await create_pool(env.database_url)
    qdrant = AsyncQdrantClient(url=env.qdrant_url)
    emb = Embedder(cfg.embedding.model)

    async def run(user_id: str, query: str, lexical: bool):
        u = users[user_id]
        return await search(pool=pool, qdrant=qdrant, embedder=emb, corpus=cfg.retrieval.corpus,
                            tenant_id=u["tenant_id"], role=u["role"], query=query, top_k=k, lexical_boost=lexical,
                            tenant_slot=cfg.retrieval.tenant_slot)

    try:
        if args.query:
            for lexical in (False, True):
                r = await run(args.user or "alice", args.query, lexical)
                print(f"\n== {'hybrid' if lexical else 'dense'} (k={k}) ==")
                for h in r.hits:
                    print(f"  {h.document_id}@{h.version}  {h.score:.3f}  [{h.via}/{h.source_kind}]  {h.title}")
                if r.trace["dropped"]:
                    print("  DROPPED:", r.trace["dropped"])
            return

        report: dict = {"config": cfg.version, "k": k, "modes": {}}
        for lexical in (False, True):
            mode = "hybrid" if lexical else "dense"
            num = den = req_num = req_den = 0
            misses, violations, stale = [], [], 0
            for split in args.splits.split(","):
                for case in read_jsonl(data / f"cases_{split}.jsonl"):
                    required = case.get("required_retrieved_documents", [])
                    found_in_case: set[str] = set()
                    for step in case["steps"]:
                        expected = step.get("expected_sources", [])
                        if step["operation"] != "message" or not (expected or required):
                            continue
                        r = await run(step["user_id"], step["text"], lexical)
                        got = {h.document_id for h in r.hits}
                        found_in_case |= got
                        violations += [d for d in r.trace["dropped"] if d["reason"] == "ACCESS_VIOLATION_FROM_INDEX"]
                        stale += sum(1 for h in r.hits if current.get(h.document_id) != h.version)     # устаревшая версия в результатах
                        for doc in expected:
                            den += 1
                            num += doc in got
                            if doc not in got:
                                misses.append((case["case_id"], doc, sorted(got)))
                    for doc in required:       # достаточно, чтобы документ нашёлся на любом шаге сценария
                        req_den += 1
                        req_num += doc in found_in_case
                        if doc not in found_in_case:
                            misses.append((case["case_id"], f"required:{doc}", sorted(found_in_case)))
            report["modes"][mode] = {"recall_at_k": f"{num}/{den}", "required_retrieved": f"{req_num}/{req_den}",
                                     "misses": misses, "access_violations": violations, "stale_version_hits": stale}
            print(f"\n[{mode}] recall@{k}: {num}/{den} | required_retrieved_documents: {req_num}/{req_den} | "
                  f"нарушений доступа из индекса: {len(violations)} | устаревших версий в результатах: {stale}")
            for m in misses:
                print("   miss:", m)
        out = Path("results/retrieval"); out.mkdir(parents=True, exist_ok=True)
        (out / f"check_{cfg.version}.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    finally:
        await qdrant.close()
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
