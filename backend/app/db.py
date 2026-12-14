"""Async SQLAlchemy engine for Supabase Postgres via the Transaction Pooler (Supavisor, port 6543).

Transaction-mode pooling hands each transaction to a possibly different server
connection, so server-side prepared statements must be off. With psycopg 3
that is `prepare_threshold=None`.
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Iterable, Sequence

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import get_settings


def normalize_db_url(url: str) -> str:
    for prefix in ("postgresql+psycopg://", "postgresql+asyncpg://", "postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    raise ValueError("DATABASE_URL must be a postgres:// or postgresql:// URI")


def make_engine(*, null_pool: bool = False) -> AsyncEngine:
    """Web: small client-side pool. Celery tasks: NullPool (one event loop per task)."""
    s = get_settings()
    kwargs: dict[str, Any] = dict(
        connect_args={"prepare_threshold": None, "application_name": "intentgraph"},
        pool_pre_ping=True,
    )
    if null_pool:
        kwargs["poolclass"] = NullPool
    else:
        kwargs.update(pool_size=5, max_overflow=5, pool_recycle=300)
    return create_async_engine(normalize_db_url(s.DATABASE_URL.get_secret_value()), **kwargs)


@asynccontextmanager
async def tx(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    async with engine.begin() as conn:
        yield conn


# ---------------------------------------------------------------- row helpers
class Vector(list):
    """Marks a list[float] parameter as a pgvector/halfvec value."""


def _bind(col: str, value: Any) -> tuple[str, Any]:
    if isinstance(value, Vector):
        lit = "[" + ",".join(f"{x:.6g}" for x in value) + "]"
        return f"CAST(:{col} AS {get_settings().EMBEDDING_SQL_TYPE})", lit
    if isinstance(value, (dict, list)):
        return f"CAST(:{col} AS jsonb)", json.dumps(value, ensure_ascii=False, default=str)
    return f":{col}", value


async def insert(conn: AsyncConnection, table: str, row: dict[str, Any], returning: str | None = None,
                 on_conflict: str = "") -> Any:
    cols, exprs, params = [], [], {}
    for k, v in row.items():
        expr, val = _bind(k, v)
        cols.append(k)
        exprs.append(expr)
        params[k] = val
    sql = f"INSERT INTO public.{table} ({', '.join(cols)}) VALUES ({', '.join(exprs)}) {on_conflict}"
    if returning:
        sql += f" RETURNING {returning}"
    res = await conn.execute(text(sql), params)
    return res.scalar_one_or_none() if returning else None


async def insert_many(conn: AsyncConnection, table: str, rows: Sequence[dict[str, Any]], on_conflict: str = "") -> int:
    for r in rows:
        await insert(conn, table, r, on_conflict=on_conflict)
    return len(rows)


async def fetch_all(conn: AsyncConnection, sql: str, **params: Any) -> list[dict[str, Any]]:
    res = await conn.execute(text(sql), params)
    return [dict(r._mapping) for r in res]


async def fetch_one(conn: AsyncConnection, sql: str, **params: Any) -> dict[str, Any] | None:
    res = await conn.execute(text(sql), params)
    r = res.first()
    return dict(r._mapping) if r else None


def chunks(seq: Sequence[Any], n: int) -> Iterable[Sequence[Any]]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]
