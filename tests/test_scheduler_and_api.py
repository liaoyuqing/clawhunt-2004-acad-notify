"""The scheduler tick and the HTTP surface.

The scan functions are covered by the acceptance tests; what is checked here is
the two thin layers around them - the tick summary a cron log would show, and the
endpoints the core team calls during integration.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.api import create_app
from app.config import TEMPLATE_KEYS
from app.scheduler import next_tick, run_tick
from app.settings import Settings

from .conftest import NOW, TEST_URL_VAR, add_enrollment, make_session_row


def test_next_tick_rounds_up_to_the_next_boundary():
    """09:03 -> 09:10, 09:10 -> 09:20, 09:59:30 -> 10:00, 09:00 -> 09:10."""
    def at(hour: int, minute: int, second: int = 0) -> datetime:
        return datetime(2026, 12, 1, hour, minute, second, tzinfo=timezone.utc)

    assert next_tick(at(9, 3)) == at(9, 10)
    assert next_tick(at(9, 10)) == at(9, 20)
    assert next_tick(at(9, 59, 30)) == at(10, 0)
    assert next_tick(at(9, 0)) == at(9, 10)


def test_tick_summary_reports_what_was_sent(tenant):
    """One tick sends the 24 hour reminder and reports it by template key."""
    row = make_session_row(tenant, starts_at=NOW + timedelta(hours=24))
    add_enrollment(tenant, row, "contact-r01", "enrolled")

    summary = run_tick(tenant.factory, tenant.service, now=NOW)
    assert summary["at"] == NOW.isoformat()
    assert summary["reminders"]["sent"] == 1
    assert summary["reminders"]["per_template"] == {"class_reminder_24h": 1}
    assert summary["review_invites"]["sent"] == 0

    again = run_tick(tenant.factory, tenant.service, now=NOW)
    assert again["reminders"]["sent"] == 0
    assert again["reminders"]["duplicates"] == 1


def test_http_endpoints_scan_and_are_idempotent(tenant):
    """Two POSTs to the reminders endpoint deliver one message, not two."""
    row = make_session_row(tenant, starts_at=NOW + timedelta(hours=2))
    add_enrollment(tenant, row, "contact-s01", "enrolled")

    settings = Settings(
        database_url=os.environ[TEST_URL_VAR],
        template_ids={key: "tpl-%02d-demo" % index for index, key in enumerate(TEMPLATE_KEYS, start=1)},
        org_id="org-demo",
        site_id="site-demo",
    )
    app = create_app(settings=settings, session_factory=tenant.factory, subscribe_sender=tenant.sender)
    client = TestClient(app)

    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert len(health.json()["templates"]) == len(TEMPLATE_KEYS)

    body = {"now": NOW.isoformat()}
    first = client.post("/internal/scans/reminders", json=body)
    second = client.post("/internal/scans/reminders", json=body)
    assert first.status_code == 200
    assert first.json()["sent"] == 1
    assert second.json()["sent"] == 0
    assert second.json()["duplicates"] == 1

    with tenant.engine.connect() as conn:
        assert conn.execute(sa.text("select count(*) from acad_notification_log")).scalar_one() == 1


def test_missing_database_url_fails_fast():
    """The app refuses to boot without a database URL, naming the variable only."""
    with pytest.raises(RuntimeError) as excinfo:
        Settings.from_env({})
    assert "ACAD_DATABASE_URL" in str(excinfo.value)


def test_settings_require_every_template_id():
    """A settings object is not built from a half-filled environment."""
    with pytest.raises(Exception) as excinfo:
        Settings.from_env({"ACAD_DATABASE_URL": "postgresql+psycopg://user@dbhost/acad"})
    assert "WX_TEMPLATE_" in str(excinfo.value)
