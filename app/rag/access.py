"""Правила доступа к документам. Применяются ДО передачи фрагментов модели:
1) в запросе к Qdrant (qdrant_filter), 2) повторно в Python (visible) как защита в глубину.
public — всем; tenant — только своей организации; operator — только оператору своей организации."""
from __future__ import annotations


def visible(scope: str, doc_tenant: str | None, viewer_tenant: str, viewer_role: str) -> bool:
    if scope == "public":
        return True
    if scope == "tenant":
        return doc_tenant == viewer_tenant
    if scope == "operator":
        return doc_tenant == viewer_tenant and viewer_role == "operator"
    return False  # неизвестная область — закрыто


def describe_filter(viewer_tenant: str, viewer_role: str) -> dict:
    """Человекочитаемое описание применённого фильтра для трассы."""
    scopes = ["public", f"tenant:{viewer_tenant}"]
    if viewer_role == "operator":
        scopes.append(f"operator:{viewer_tenant}")
    return {"status": "current", "active": True, "allowed": scopes}


def qdrant_filter(viewer_tenant: str, viewer_role: str):
    from qdrant_client import models as m   # импорт здесь: чистая часть модуля не зависит от qdrant

    def eq(key: str, value):
        return m.FieldCondition(key=key, match=m.MatchValue(value=value))

    allowed = [eq("scope", "public"), m.Filter(must=[eq("scope", "tenant"), eq("tenant_id", viewer_tenant)])]
    if viewer_role == "operator":
        allowed.append(m.Filter(must=[eq("scope", "operator"), eq("tenant_id", viewer_tenant)]))
    return m.Filter(must=[eq("active", True), eq("status", "current"), m.Filter(should=allowed)])


def qdrant_scoped_filter(viewer_tenant: str, viewer_role: str):
    """Только документы ОРГАНИЗАЦИИ (scope=tenant) и, для оператора, операторские (scope=operator) — той же организации.
    Те же ограничения доступа, что и в qdrant_filter, но без public: используется для гарантированного слота."""
    from qdrant_client import models as m

    def eq(key: str, value):
        return m.FieldCondition(key=key, match=m.MatchValue(value=value))

    allowed = [m.Filter(must=[eq("scope", "tenant"), eq("tenant_id", viewer_tenant)])]
    if viewer_role == "operator":
        allowed.append(m.Filter(must=[eq("scope", "operator"), eq("tenant_id", viewer_tenant)]))
    return m.Filter(must=[eq("active", True), eq("status", "current"), m.Filter(should=allowed)])
