"""Engine and session helpers.

The connection URL always comes from an environment variable; no credential is
hard-coded and no default points at a live server. Only the PostgreSQL dialect
is supported on purpose: the insert path relies on ``ON CONFLICT DO NOTHING``,
which the order also relies on for cross-worker idempotency.
"""
from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .models import Base

DEFAULT_ENV_VAR = "ACAD_DATABASE_URL"


def normalise_url(url: str) -> str:
    """Force the psycopg 3 driver and reject anything that is not PostgreSQL."""
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql+psycopg://"):
        return url
    raise ValueError(
        "this service needs a PostgreSQL URL (postgresql+psycopg), got scheme: "
        + url.split("://", 1)[0]
    )


def url_from_env(environ: dict[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    raw = env.get(DEFAULT_ENV_VAR)
    if raw is None or not raw.strip():
        raise RuntimeError("missing required environment variable: " + DEFAULT_ENV_VAR)
    return normalise_url(raw.strip())


def make_engine(url: str, echo: bool = False) -> Engine:
    return create_engine(url, echo=echo, pool_pre_ping=True, future=True)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Commit on success, roll back on any exception."""
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def create_all(engine: Engine) -> None:
    """Create tables; used by the tests only, production uses Alembic."""
    Base.metadata.create_all(engine)


def ping(engine: Engine) -> str:
    """Return the server version string; used by the environment check."""
    with engine.connect() as conn:
        return conn.execute(text("select version()")).scalar_one()
