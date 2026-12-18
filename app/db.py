"""Пул соединений Postgres и применение схемы. Без ORM и миграций: schema.sql идемпотентна."""
from __future__ import annotations

from pathlib import Path

from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

SCHEMA_SQL = Path(__file__).with_name("schema.sql")


async def create_pool(dsn: str) -> AsyncConnectionPool:
    info = conninfo_to_dict(dsn)
    target = f"{info.get('host')}:{info.get('port', 5432)}/{info.get('dbname')}"
    pool = AsyncConnectionPool(dsn, min_size=1, max_size=10, open=False, kwargs={"row_factory": dict_row})
    try:
        await pool.open(wait=True, timeout=30)
    except Exception as e:  # noqa: BLE001
        await pool.close()
        raise RuntimeError(f"Postgres недоступен по адресу {target}: {type(e).__name__}") from e
    return pool


async def apply_schema(pool: AsyncConnectionPool) -> None:
    async with pool.connection() as conn:
        await conn.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
