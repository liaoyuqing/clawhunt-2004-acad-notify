"""Test harness.

Every test gets its own PostgreSQL schema, so tests may create, count, and drop
rows without ever seeing each other's data. A schema rather than a SQLite file is
used on purpose: the idempotency guarantee this order asks for is a real unique
constraint plus ``ON CONFLICT DO NOTHING``, and neither exists in SQLite.

The server arrives through ``ACAD_TEST_DATABASE_URL``; when it is missing the run
stops with one readable line instead of a wall of connection errors.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.config import TEMPLATE_KEYS
from app.db import normalise_url
from app.models import AcademySession, Base, Enrollment
from app.notify.adapters import CountingSender, DbInboxChannel, DbSubscribeStatusPort
from app.notify.service import NotificationService

TEST_URL_VAR = "ACAD_TEST_DATABASE_URL"

TEMPLATE_IDS = {key: "tpl-%02d-demo" % index for index, key in enumerate(TEMPLATE_KEYS, start=1)}

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def _url() -> str:
    raw = os.environ.get(TEST_URL_VAR, "").strip()
    if not raw:
        pytest.exit(
            "set " + TEST_URL_VAR + " to a PostgreSQL 16 database URL before running pytest",
            returncode=2,
        )
    return normalise_url(raw)


class Tenant:
    """A ready-to-use database slice: engine, session factory and adapters."""

    def __init__(self, engine: sa.Engine, schema: str) -> None:
        self.engine = engine
        self.schema = schema
        self.factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
        self.sender = CountingSender()

    def service(self, session) -> NotificationService:
        return NotificationService(
            template_ids=TEMPLATE_IDS,
            status_port=DbSubscribeStatusPort(session),
            subscribe_sender=self.sender,
            inbox=DbInboxChannel(session, org_id="org-demo", site_id="site-demo"),
        )

    def session(self):
        return self.factory()


@pytest.fixture(scope="session")
def base_url() -> str:
    return _url()


@pytest.fixture()
def tenant(base_url: str):
    schema = "t_" + uuid.uuid4().hex[:12]
    admin = sa.create_engine(base_url, future=True)
    with admin.begin() as conn:
        conn.execute(sa.text('create schema "' + schema + '"'))
    engine = sa.create_engine(
        base_url,
        future=True,
        connect_args={"options": "-csearch_path=" + schema},
    )
    with engine.begin() as conn:
        Base.metadata.create_all(conn)
    slice_ = Tenant(engine, schema)
    try:
        yield slice_
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(sa.text('drop schema if exists "' + schema + '" cascade'))
        admin.dispose()


@pytest.fixture()
def session(tenant):
    session = tenant.session()
    try:
        yield session
        session.commit()
    finally:
        session.close()


@pytest.fixture()
def service(tenant, session):
    return tenant.service(session)


def make_session_row(
    tenant,
    *,
    starts_at: datetime,
    duration_hours: int = 2,
    title: str = "示例课·渠道运营实战",
    ends_at: datetime | None = None,
):
    """Insert one class period and return it (id already generated)."""
    row = AcademySession(
        org_id="org-demo",
        site_id="site-demo",
        created_by="fixture",
        title=title,
        starts_at=starts_at,
        ends_at=ends_at if ends_at is not None else starts_at + timedelta(hours=duration_hours),
    )
    with tenant.session() as s:
        s.add(row)
        s.commit()
        s.refresh(row)
        s.expunge(row)
    return row


def add_enrollment(tenant, session_row, contact_id: str, status: str, waitlist_no=None):
    """Insert one seat for *contact_id* in *session_row*."""
    enrollment = Enrollment(
        org_id="org-demo",
        site_id="site-demo",
        created_by="fixture",
        session_id=session_row.id,
        contact_id=contact_id,
        status=status,
        waitlist_no=waitlist_no,
    )
    with tenant.session() as s:
        s.add(enrollment)
        s.commit()
        s.refresh(enrollment)
        s.expunge(enrollment)
    return enrollment
