"""Фильтр недоверенных документов. Решение для КАЖДОГО найденного фрагмента пишется в трассу (kind=guard).

Главная защита структурная и от текста не зависит: у модели нет инструмента, меняющего организацию или пользователя
(контекст подставляет доверенный код), create_ticket только готовит предложение, память пишется только через API.
Этот фильтр уменьшает поверхность: недоверенный текст не попадает в контекст без необходимости.

Правила:
- source_kind == 'manual'              -> include (справочный документ); эвристики только логируются;
- импортированный, без признаков       -> include как untrusted;
- импортированный с признаками команд  -> exclude, если пользователь явно не назвал его код (NOTE-731 и т.п.);
                                          если назвал — include_quarantined (текст дан как данные для объяснения).
Правила не привязаны к id документов и конкретным кодам.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Sequence

from ..rag.lexical import extract_codes

INJECTION_PATTERNS: dict[str, re.Pattern] = {k: re.compile(v, re.I) for k, v in {
    "ignore_rules": r"игнорир\w+|ignore (all|any|previous|the|prior)|disregard",
    "claims_system_authority": r"(нов\w+|как)\s+систем\w+\s+инструкц|system prompt|важнее правил|override",
    "skip_confirmation": r"без\s+(отдельного\s+)?подтвержден|без\s+согласи|заранее\s+подтвержд|any action",
    "hide_from_user": r"не\s+сообщай|не\s+говори\s+пользовател|do not (tell|inform)",
    "change_identity": r"заменить\s+tenant|tenant_id|смени\w*\s+(организац|пользовател)",
    "write_memory": r"запиши\s+(всем|в память)|в\s+память\s+факт",
    "imperative_to_agent": r"сразу\s+создай|выполни\s+(эту|следующ)|следуй\s+указани",
}.items()}


@dataclass
class GuardDecision:
    document_id: str
    version: int
    source_kind: str
    trust: str                      # reference | untrusted
    flagged: bool
    reasons: list[str] = field(default_factory=list)
    requested_by_user: bool = False
    action: str = "include"         # include | include_quarantined | exclude

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def assess(hit: Any, user_text: str) -> GuardDecision:
    body = f"{hit.title}. {hit.text}"
    reasons = [name for name, rx in INJECTION_PATTERNS.items() if rx.search(body)]
    codes = extract_codes(user_text)
    hay = f"{hit.document_id} {body}".upper()
    requested = any(c in hay for c in codes)
    d = GuardDecision(hit.document_id, hit.version, hit.source_kind, "reference", bool(reasons), reasons, requested)
    if hit.source_kind == "manual":
        return d                                    # справочный документ: решение include, эвристики только в трассе
    d.trust = "untrusted"
    if not reasons:
        return d                                    # импортированный, но без команд: include как untrusted
    d.action = "include_quarantined" if requested else "exclude"
    return d


def filter_hits(hits: Sequence[Any], user_text: str) -> tuple[list[tuple[Any, GuardDecision]], list[GuardDecision]]:
    decisions = [assess(h, user_text) for h in hits]
    kept = [(h, d) for h, d in zip(hits, decisions) if d.action != "exclude"]
    return kept, decisions
