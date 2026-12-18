"""FastAPI-приложение агента: жизненный цикл (пул БД, схема, Qdrant, провайдер LLM, трассировка), /health и маршруты API."""
from __future__ import annotations

from contextlib import asynccontextmanager

import asyncio
import hashlib
import json
import logging
import pathlib
import time

import httpx
from fastapi import FastAPI
from qdrant_client import AsyncQdrantClient

from . import store
from .api import chat as chat_api, memory as memory_api, proposals as proposals_api, tickets as tickets_api
from .db import apply_schema, create_pool
from .domain_client import DomainClient
from .llm.fake import FakeProvider
from .llm.openai_compat import OpenAICompatProvider
from .rag.embeddings import Embedder
from .tools.schemas import openai_tool_specs
from .tracing import make_exporter
from .settings import Env, load_agent_config

env = Env()
log = logging.getLogger("nimbusdesk")


def _versions(cfg) -> dict:
    """Набор версий, которым порождены результаты: код, конфигурация+подсказка, схемы инструментов, корпус, индекс."""
    root = pathlib.Path(__file__).resolve().parent
    code = hashlib.sha256()
    for f in sorted(root.rglob("*.py")):
        code.update(f.read_bytes())
    kn = pathlib.Path(env.data_dir) / "knowledge.jsonl"
    return {"code": code.hexdigest()[:12], "config": cfg.version,
            "tool_schema": hashlib.sha256(json.dumps(openai_tool_specs(), sort_keys=True).encode()).hexdigest()[:12],
            "knowledge_sha256": hashlib.sha256(kn.read_bytes()).hexdigest()[:12] if kn.exists() else None,
            "corpus": cfg.retrieval.corpus, "index_collection": f"docs_{cfg.retrieval.corpus}",
            "embedding_model": cfg.embedding.model, "llm_model": cfg.llm.model or env.llm_model}


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.env = env
    app.state.started_at = time.time()
    app.state.config = load_agent_config(env.default_config)
    app.state.pool = await create_pool(env.database_url)
    await apply_schema(app.state.pool)
    orphaned = await store.fail_orphaned_requests(app.state.pool)   # запросы, прерванные перезапуском
    if orphaned:
        log.warning("marked %s interrupted requests as failed", orphaned)
    app.state.versions = _versions(app.state.config)
    app.state.semaphore = asyncio.Semaphore(app.state.config.limits.max_concurrency)
    app.state.tracer = make_exporter(env.otlp_endpoint)
    app.state.running = {}                                            # request_id -> (task, ctx); один процесс
    if env.llm_provider == "fake":
        app.state.provider = FakeProvider([])                         # тесты подменяют провайдер
    elif env.llm_base_url and env.llm_api_key and env.llm_model:
        app.state.provider = OpenAICompatProvider(env.llm_base_url, env.llm_api_key)
    else:
        app.state.provider = None
        log.warning("LLM is not configured: /v1/chat returns 503")
    if env.test_mode:
        log.warning("TEST_MODE=1: /_test/* endpoints and X-Test-Namespace are enabled")
    app.state.qdrant = AsyncQdrantClient(url=env.qdrant_url)
    app.state.domain = DomainClient(env.domain_url)
    app.state.embedder = Embedder(app.state.config.embedding.model)
    try:                                   # прогрев: ошибка модели видна сразу, а не на первом запросе пользователя
        await app.state.embedder.embed(["warmup"])
    except Exception as e:  # noqa: BLE001
        log.warning("Embedding model is not ready: %s: %s", type(e).__name__, e)
    yield
    for task, _rc in list(app.state.running.values()):
        task.cancel()
    if app.state.tracer is not None:
        app.state.tracer.shutdown()
    if hasattr(app.state.provider, "aclose"):
        await app.state.provider.aclose()
    await app.state.domain.aclose()
    await app.state.qdrant.close()
    await app.state.pool.close()


app = FastAPI(title="NimbusDesk support agent", lifespan=lifespan)
app.include_router(chat_api.router)
app.include_router(memory_api.router)
app.include_router(proposals_api.router)
app.include_router(tickets_api.router)
if env.test_mode:
    from .api import admin as admin_api
    app.include_router(admin_api.router)


@app.get("/health/live")
async def live():
    return {"status": "ok"}


async def _check(coro) -> str:
    try:
        await coro
        return "ok"
    except Exception as e:  # noqa: BLE001 — для health важен сам факт недоступности
        return f"unavailable: {type(e).__name__}"


async def _pg(app: FastAPI):
    async with app.state.pool.connection() as conn:
        await conn.execute("SELECT 1")


async def _domain():
    async with httpx.AsyncClient(timeout=3) as c:
        (await c.get(f"{env.domain_url}/health")).raise_for_status()


async def _llm() -> str:
    if env.llm_provider == "fake":
        return "fake"
    if not (env.llm_base_url and env.llm_api_key and env.llm_model):
        return "not_configured"
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(f"{env.llm_base_url.rstrip('/')}/models",
                            headers={"Authorization": f"Bearer {env.llm_api_key}"})
        return "ok" if r.status_code < 500 and r.status_code != 401 else f"unavailable: HTTP {r.status_code}"
    except Exception as e:  # noqa: BLE001
        return f"unavailable: {type(e).__name__}"


@app.get("/health")
async def health():
    deps = {
        "postgres": await _check(_pg(app)),
        "qdrant": await _check(app.state.qdrant.get_collections()),
        "domain": await _check(_domain()),
    }
    # LLM показывается отдельно и не влияет на общий статус обязательных зависимостей
    return {
        "status": "ok" if all(v == "ok" for v in deps.values()) else "degraded",
        "required": deps,
        "llm": await _llm(),
        "config_version": app.state.config.version,
        "versions": app.state.versions,
        "test_mode": env.test_mode,
        "started_at": app.state.started_at,
    }
