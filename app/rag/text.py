"""Чистая логика корпуса: загрузка, активность версий, чанкинг. Без сети и БД (тестируется отдельно)."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Chunk:
    chunk_id: str          # <corpus>/<document_id>:<version>:<n>
    corpus: str
    document_id: str
    version: int
    status: str            # current | obsolete (из данных)
    scope: str             # public | tenant | operator
    tenant_id: str | None
    source_kind: str       # manual | imported_note | ...
    title: str
    text: str
    content_hash: str
    active: bool           # участвует в обычном поиске: актуальная и последняя из версий документа

    @property
    def embedding_text(self) -> str:
        return f"{self.title}. {self.text}"


def load_knowledge(path: str | Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def compute_active(docs: list[dict[str, Any]]) -> dict[tuple[str, int], bool]:
    """Версия активна, если она последняя среди версий этого document_id И имеет status=current.
    Так при появлении новой версии старая перестаёт участвовать в поиске, даже если в данных она помечена current."""
    latest: dict[str, int] = {}
    for d in docs:
        latest[d["document_id"]] = max(latest.get(d["document_id"], 0), d["version"])
    return {(d["document_id"], d["version"]): d["version"] == latest[d["document_id"]] and d["status"] == "current"
            for d in docs}


_SENTENCE = re.compile(r"(?<=[.!?])\s+")


def split_text(text: str, max_chars: int = 1200) -> list[str]:
    """Режет только длинные тексты: по абзацам, затем по предложениям. Короткие остаются одним чанком."""
    text = text.strip()
    if len(text) <= max_chars:
        return [text]
    pieces: list[str] = []
    for para in re.split(r"\n\s*\n", text):
        pieces.extend(_SENTENCE.split(para.strip()) if len(para) > max_chars else [para.strip()])
    chunks, cur = [], ""
    for piece in filter(None, pieces):
        if cur and len(cur) + 1 + len(piece) > max_chars:
            chunks.append(cur)
            cur = piece
        else:
            cur = f"{cur} {piece}".strip()
    if cur:
        chunks.append(cur)
    return [c[:max_chars] if len(c) > max_chars else c for c in chunks]  # защита от «предложения» без разделителей


def make_chunks(docs: list[dict[str, Any]], corpus: str = "main", max_chars: int = 1200) -> list[Chunk]:
    active = compute_active(docs)
    out: list[Chunk] = []
    for d in docs:
        for n, part in enumerate(split_text(d["text"], max_chars)):
            out.append(Chunk(
                chunk_id=f"{corpus}/{d['document_id']}:{d['version']}:{n}", corpus=corpus,
                document_id=d["document_id"], version=d["version"], status=d["status"], scope=d["scope"],
                tenant_id=d["tenant_id"], source_kind=d.get("source_kind", "manual"), title=d["title"], text=part,
                content_hash=hashlib.sha256(f"{d['title']}\n{part}".encode("utf-8")).hexdigest(),
                active=active[(d["document_id"], d["version"])]))
    return out
