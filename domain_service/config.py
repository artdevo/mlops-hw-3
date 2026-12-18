"""Конфигурация доменного сервиса из окружения."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", ROOT / "data"))


def db_path() -> Path:
    return Path(os.environ.get("DOMAIN_DB_PATH", "/var/lib/domain/domain.db"))


def test_mode() -> bool:
    return os.environ.get("TEST_MODE", "0") == "1"


def load_tokens() -> dict[str, str]:
    """TOKEN_ALICE=... -> {'alice': '...'}. Токены не логируются."""
    return {k[len("TOKEN_"):].lower(): v for k, v in os.environ.items() if k.startswith("TOKEN_") and v}
