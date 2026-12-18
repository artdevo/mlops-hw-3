"""make metrics: показатели эксплуатации по данным Postgres (доли ошибок, отмен, повторов, остановок по лимиту; токены; задержки).

  make metrics                                   # все запросы
  make metrics ARGS="--ns-prefix ld-"            # только нагрузочные прогоны; ev- — оценка
Границы: «первый текст» — до первого непустого фрагмента ответа клиенту; отменённые и неуспешные запросы в задержках не участвуют,
но входят в доли исходов. Токены берутся из usage провайдера; оценочные помечены tokens_estimated.
"""
import argparse
import asyncio
import json

from app.db import create_pool
from app.settings import Env


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ns-prefix", default="")
    args = ap.parse_args()
    like = args.ns_prefix + "%"
    pool = await create_pool(Env().database_url)
    out: dict = {}
    async with pool.connection() as c:
        async def q(sql, *p):
            cur = await c.execute(sql, p)
            return await cur.fetchall()
        total = (await q("SELECT count(*) n FROM app.requests WHERE ns LIKE %s", like))[0]["n"]
        out["requests_total"] = total
        out["outcomes"] = await q("SELECT status, COALESCE(status_reason,'-') AS reason, count(*) n FROM app.requests WHERE ns LIKE %s "
                                  "GROUP BY 1,2 ORDER BY n DESC", like)
        out["completed_latency_and_usage"] = (await q(
            "SELECT count(*) n, avg(llm_calls) avg_llm_calls, avg(input_tokens) avg_in, avg(output_tokens) avg_out, "
            "percentile_cont(0.5) WITHIN GROUP (ORDER BY first_text_ms) first_text_p50, "
            "percentile_cont(0.95) WITHIN GROUP (ORDER BY first_text_ms) first_text_p95, "
            "percentile_cont(0.5) WITHIN GROUP (ORDER BY total_ms) total_p50, percentile_cont(0.95) WITHIN GROUP (ORDER BY total_ms) total_p95, "
            "sum(cost) cost_sum FROM app.requests WHERE ns LIKE %s AND status='completed'", like))[0]
        out["llm_calls"] = (await q(
            "SELECT count(*) n, count(*) FILTER (WHERE retry > 0) retried, count(*) FILTER (WHERE error='LLMRateLimited') rate_limited, "
            "count(*) FILTER (WHERE status='error') errors, count(*) FILTER (WHERE tokens_estimated) tokens_estimated, "
            "percentile_cont(0.5) WITHIN GROUP (ORDER BY ttft_ms) ttft_p50, percentile_cont(0.95) WITHIN GROUP (ORDER BY ttft_ms) ttft_p95 "
            "FROM app.llm_calls WHERE ns LIKE %s", like))[0]
        out["tools"] = await q("SELECT name, status, count(*) n, avg(duration_ms) avg_ms, percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) p95_ms "
                               "FROM app.tool_calls WHERE ns LIKE %s GROUP BY 1,2 ORDER BY 1,2", like)
        out["retrieval_ms"] = (await q(
            "SELECT count(*) n, avg((payload->>'duration_ms')::float) avg_ms, percentile_cont(0.95) WITHIN GROUP (ORDER BY (payload->>'duration_ms')::float) p95_ms "
            "FROM app.trace_events WHERE ns LIKE %s AND kind='retrieval' AND payload ? 'duration_ms'", like))[0]
        out["config_versions"] = await q("SELECT config_version, count(*) n FROM app.requests WHERE ns LIKE %s GROUP BY 1 ORDER BY n DESC", like)
    await pool.close()
    print(json.dumps(out, ensure_ascii=False, indent=1, default=lambda v: round(float(v), 2)))


if __name__ == "__main__":
    asyncio.run(main())
