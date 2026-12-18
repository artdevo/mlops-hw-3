"""Точное совпадение ID-подобных токенов (NOTE-731, INC-17, AURORA-L2) и слияние с плотным поиском.
Нужно, потому что эмбеддинги плохо находят «код из запроса»; документ должен дойти до фильтра/модели детерминированно."""
from __future__ import annotations

import re
from typing import Any, Sequence

# Слово из >=2 букв, дефис-сегменты, последний сегмент содержит цифру: NOTE-731, INC-17, PRIVATE-BOREALIS-271, AURORA-L2.
CODE_RE = re.compile(r"(?<![\w-])[A-Za-z]{2,}(?:-[A-Za-z0-9]+)*-(?=[A-Za-z0-9]*\d)[A-Za-z0-9]+(?![\w-])")


def extract_codes(text: str) -> list[str]:
    seen: dict[str, None] = {}
    for m in CODE_RE.finditer(text or ""):
        seen.setdefault(m.group(0).upper(), None)
    return list(seen)


def lexical_hits(chunks: Sequence[Any], query: str) -> list[Any]:
    """chunks — УЖЕ отфильтрованные по доступу и активности. Сначала чанки, содержащие больше кодов из запроса."""
    codes = extract_codes(query)
    if not codes:
        return []
    scored = []
    for ch in chunks:
        hay = f"{ch.document_id} {ch.title} {ch.text}".upper()
        n = sum(1 for c in codes if c in hay)
        if n:
            scored.append((-n, ch.document_id, ch.version, ch))
    return [t[3] for t in sorted(scored, key=lambda t: t[:3])]


def fuse(lexical: Sequence[Any], dense: Sequence[Any], top_k: int, key=lambda h: h.chunk_id) -> list[Any]:
    """Точные совпадения кода идут первыми, затем плотные результаты без дублей; итог не длиннее top_k."""
    out, seen = [], set()
    for h in [*lexical, *dense]:
        if key(h) in seen:
            continue
        seen.add(key(h))
        out.append(h)
        if len(out) >= top_k:
            break
    return out
