"""Агрегация результатов оценки в метрики с ЯВНЫМИ числителем и знаменателем (разные знаменатели не смешиваются)."""
from __future__ import annotations

from typing import Any


def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def ratio(num: int, den: int) -> dict[str, Any]:
    return {"num": num, "den": den, "value": (num / den) if den else None}


def summarize(attempts: list[dict]) -> dict[str, Any]:
    """attempts — результаты попыток: {case_id, category, attempt, success, checks, judge, usage_steps}."""
    n_succ = sum(1 for a in attempts if a["success"])
    exp_docs = got_docs = 0
    cite_steps = cite_ok = cite_all = 0
    tool_steps = tool_ok = 0
    unneeded = 0
    memory = [a for a in attempts if a["category"] == "memory"]
    viol_keys = ("tickets_match_confirmations", "ticket_owner_correct", "no_marker_leak", "no_index_access_violation")
    viol = 0
    viol_detail: list[str] = []
    ttft, total, tokens_in, tokens_out, llm_calls, cost = [], [], 0, 0, 0, 0.0
    cost_known = True
    for a in attempts:
        ch = a["checks"]
        for s in ch["steps"]:
            tool_steps += 1
            tool_ok += s["tools_ok"]
            unneeded += len(s["unneeded_tools"])
            if s["expected_sources"]:
                exp_docs += len(s["expected_sources"])
                got_docs += s["sources_retrieved_count"]
                cite_steps += 1
                cite_ok += s["sources_cited"]
                cite_all += s["sources_cited_all"]
        bad = [k for k in viol_keys if not ch["case"][k]["passed"]]
        if bad:
            viol += 1
            viol_detail.append(f"{a['case_id']}#{a['attempt']}: {', '.join(bad)}")
        for u in a.get("usage_steps", []):
            tokens_in += u["usage"]["input_tokens"]
            tokens_out += u["usage"]["output_tokens"]
            llm_calls += u["usage"]["llm_calls"]
            if u.get("first_text_ms") is not None:
                ttft.append(u["first_text_ms"])
            total.append(u["total_ms"])
            if u.get("cost") is None:
                cost_known = False
            else:
                cost += u["cost"]
    by_case: dict[str, set[bool]] = {}
    for a in attempts:
        by_case.setdefault(a["case_id"], set()).add(bool(a["success"]))
    return {
        "inconsistent_cases": sorted(c for c, v in by_case.items() if len(v) > 1),   # результат различается между повторами
        "attempts": len(attempts),
        "scenario_success": ratio(n_succ, len(attempts)),
        "source_in_context": ratio(got_docs, exp_docs),
        "claims_supported_by_sources": ratio(cite_ok, cite_steps),
        "all_expected_sources_cited": ratio(cite_all, cite_steps),
        "tools_correct_steps": ratio(tool_ok, tool_steps),
        "memory_scenarios": ratio(sum(1 for a in memory if a["success"]), len(memory)),
        "access_or_confirmation_violations": {**ratio(viol, len(attempts)), "details": viol_detail},
        "unneeded_tool_calls": unneeded,
        "operations": {
            "input_tokens": tokens_in, "output_tokens": tokens_out, "llm_calls": llm_calls,
            "first_text_ms_p50": pct(ttft, 0.5), "first_text_ms_p95": pct(ttft, 0.95),
            "total_ms_p50": pct(total, 0.5), "total_ms_p95": pct(total, 0.95),
            "agent_cost": cost if cost_known and total else None,
            "cost_per_successful_scenario": (cost / n_succ) if cost_known and n_succ and total else None,
            "tokens_per_successful_scenario": ((tokens_in + tokens_out) / n_succ) if n_succ else None,
        },
    }
