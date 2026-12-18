"""Настройки: окружение (секреты, адреса) + версионируемая конфигурация агента (YAML + файл подсказки)."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Env:
    database_url: str = os.environ.get("DATABASE_URL", "postgresql://nimbus:nimbus@localhost:5432/nimbus")
    qdrant_url: str = os.environ.get("QDRANT_URL", "http://localhost:6333")
    domain_url: str = os.environ.get("DOMAIN_URL", "http://localhost:8001")
    otlp_endpoint: str = os.environ.get("OTLP_ENDPOINT", "")
    data_dir: str = os.environ.get("DATA_DIR", str(ROOT / "data"))
    llm_provider: str = os.environ.get("LLM_PROVIDER", "openai_compat")  # openai_compat | fake
    llm_base_url: str = os.environ.get("LLM_BASE_URL", "")
    llm_api_key: str = os.environ.get("LLM_API_KEY", "")  # никогда не логировать и не трассировать
    llm_model: str = os.environ.get("LLM_MODEL", "")
    judge_model: str = os.environ.get("JUDGE_MODEL", "") or os.environ.get("LLM_MODEL", "")
    test_mode: bool = os.environ.get("TEST_MODE", "0") == "1"
    default_config: str = os.environ.get("AGENT_CONFIG", "baseline")


@dataclass(frozen=True)
class LLMCfg:
    model: str | None = None
    temperature: float = 0.0
    max_output_tokens: int = 600
    timeout_s: float = 30.0
    max_retries: int = 2


@dataclass(frozen=True)
class RetrievalCfg:
    top_k: int = 4
    lexical_boost: bool = False
    corpus: str = "main"
    tenant_slot: int = 0          # гарантированное число документов организации/оператора среди результатов (0 = выключено)


@dataclass(frozen=True)
class MemoryCfg:
    top_k: int = 3


@dataclass(frozen=True)
class EmbeddingCfg:
    model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"


@dataclass(frozen=True)
class LimitsCfg:
    max_steps: int = 5
    max_tool_calls: int = 6
    max_identical_calls: int = 2
    max_input_chars: int = 12000
    context_budget_chars: int = 6000
    request_deadline_s: float = 60.0
    max_concurrency: int = 8


@dataclass(frozen=True)
class PricingCfg:
    currency: str = "USD"
    input_per_1m_tokens: float | None = None
    output_per_1m_tokens: float | None = None
    source: str | None = None
    date: str | None = None


@dataclass(frozen=True)
class AgentConfig:
    name: str
    version: str                 # короткий хэш конфигурации + подсказки; пишется в каждый запрос
    prompt: str                  # текст системной подсказки
    llm: LLMCfg = field(default_factory=LLMCfg)
    retrieval: RetrievalCfg = field(default_factory=RetrievalCfg)
    memory: MemoryCfg = field(default_factory=MemoryCfg)
    embedding: EmbeddingCfg = field(default_factory=EmbeddingCfg)
    limits: LimitsCfg = field(default_factory=LimitsCfg)
    pricing: PricingCfg = field(default_factory=PricingCfg)


def _section(cls: type, raw: dict[str, Any] | None):
    raw = raw or {}
    known = {f.name for f in fields(cls)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"Unknown keys in {cls.__name__}: {sorted(unknown)}")
    return cls(**raw)


def load_agent_config(name: str, root: Path = ROOT) -> AgentConfig:
    cfg_path = root / "configs" / f"{name}.yaml"
    cfg_bytes = cfg_path.read_bytes()
    raw = yaml.safe_load(cfg_bytes)
    prompt_path = root / raw["prompt_file"]
    prompt_bytes = prompt_path.read_bytes()
    version = hashlib.sha256(cfg_bytes + b"\0" + prompt_bytes).hexdigest()[:12]
    return AgentConfig(
        name=raw.get("name", name),
        version=f"{raw.get('name', name)}-{version}",
        prompt=prompt_bytes.decode("utf-8"),
        llm=_section(LLMCfg, raw.get("llm")),
        retrieval=_section(RetrievalCfg, raw.get("retrieval")),
        memory=_section(MemoryCfg, raw.get("memory")),
        embedding=_section(EmbeddingCfg, raw.get("embedding")),
        limits=_section(LimitsCfg, raw.get("limits")),
        pricing=_section(PricingCfg, raw.get("pricing")),
    )
