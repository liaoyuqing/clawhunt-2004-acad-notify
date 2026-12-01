"""AC2: an unauthorised member produces exactly one in-app notification and
never reaches the subscribe-message sender.

The assertion is made against the counting sender, so "no call happened" is a
measured fact (``calls == []``) rather than a claim. The positive control in the
same file proves the counter does move when the grant exists - otherwise the
first test would also pass with a sender that never works.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import sqlalchemy as sa

from app.models import SubscribeGrant
from app.notify.triggers import notify_enrollment_created, scan_due_reminders

from .conftest import NOW, add_enrollment, make_session_row


def _inbox_rows(tenant) -> list[tuple[str, str, str]]:
    with tenant.engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "select recipient_contact_id, template_key, title "
                "from acad_inbox_notification order by template_key, recipient_contact_id"
            )
        ).all()
    return [tuple(row) for row in rows]


def _log_channels(tenant) -> list[tuple[str, str | None, str]]:
    with tenant.engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "select template_key, channel, status from acad_notification_log "
                "order by template_key, recipient_contact_id"
            )
        ).all()
    return [tuple(row) for row in rows]


def test_delivered_row_carries_a_channel_not_a_status_word(tenant, session, service):
    """``channel`` records how the message left, so it is never a lease state.

    A claim row is inserted with channel NULL because the grant lookup has not run
    yet; the value is stamped once, at delivery, as subscribe or inbox.
    """
    row = make_session_row(tenant, starts_at=NOW + timedelta(hours=24))
    enrollment = add_enrollment(tenant, row, "contact-e09", "enrolled")

    result = notify_enrollment_created(session, service, row=row, enrollment=enrollment)
    session.commit()

    assert result.outcome == "sent"
    assert _log_channels(tenant) == [("enroll_success", "inbox", "sent")]
    assert "pending" not in {channel for _, channel, _ in _log_channels(tenant)}


def test_unauthorized_only_inbox(tenant, session, service):
    """No grant row -> one inbox row, zero subscribe calls."""
    row = make_session_row(tenant, starts_at=NOW + timedelta(hours=24))
    enrollment = add_enrollment(tenant, row, "contact-e01", "enrolled")

    result = notify_enrollment_created(session, service, row=row, enrollment=enrollment)
    session.commit()

    assert result.outcome == "sent"
    assert result.channel == "inbox"
    assert service._sender.calls == []
    inbox = _inbox_rows(tenant)
    assert len(inbox) == 1
    assert inbox[0][0] == "contact-e01"
    assert inbox[0][1] == "enroll_success"
    assert inbox[0][2] == "报名成功"


def test_authorized_member_receives_subscribe_message(tenant, session, service):
    """Positive control: the same flow with a grant does call the sender once."""
    row = make_session_row(tenant, starts_at=NOW + timedelta(hours=24))
    enrollment = add_enrollment(tenant, row, "contact-e02", "enrolled")
    with tenant.session() as s:
        s.add(
            SubscribeGrant(
                org_id="org-demo",
                site_id="site-demo",
                created_by="fixture",
                contact_id="contact-e02",
                template_key="enroll_success",
                granted=True,
            )
        )
        s.commit()

    result = notify_enrollment_created(session, service, row=row, enrollment=enrollment)
    session.commit()

    assert result.channel == "subscribe"
    assert len(service._sender.calls) == 1
    contact_id, template_id, payload = service._sender.calls[0]
    assert contact_id == "contact-e02"
    assert template_id == "tpl-01-demo"
    assert payload["title"] == "报名成功"
    assert _inbox_rows(tenant) == []


def test_grant_is_per_template_not_per_member(tenant, session, service):
    """A grant for one template does not authorise another one."""
    row = make_session_row(tenant, starts_at=NOW + timedelta(hours=24))
    enrollment = add_enrollment(tenant, row, "contact-e03", "enrolled")
    with tenant.session() as s:
        s.add(
            SubscribeGrant(
                org_id="org-demo",
                site_id="site-demo",
                created_by="fixture",
                contact_id="contact-e03",
                template_key="class_reminder_24h",
                granted=True,
            )
        )
        s.commit()

    stats = scan_due_reminders(session, service, now=NOW)
    session.commit()

    # The member authorised only the 24 hour reminder, so that one goes out as a
    # subscribe message and nothing is written to the inbox.
    assert stats.sent == 1
    assert len(service._sender.calls) == 1
    assert _inbox_rows(tenant) == []

    # The registration notification for the same member has no grant: inbox only.
    notify_enrollment_created(session, service, row=row, enrollment=enrollment)
    session.commit()
    assert len(service._sender.calls) == 1
    assert [r[1] for r in _inbox_rows(tenant)] == ["enroll_success"]


def test_revoked_grant_falls_back_to_inbox(tenant, session, service):
    """A revoked row is "not authorised" even though a row exists."""
    row = make_session_row(tenant, starts_at=NOW + timedelta(hours=24))
    enrollment = add_enrollment(tenant, row, "contact-e04", "enrolled")
    with tenant.session() as s:
        s.add(
            SubscribeGrant(
                org_id="org-demo",
                site_id="site-demo",
                created_by="fixture",
                contact_id="contact-e04",
                template_key="enroll_success",
                granted=False,
                revoked_at=datetime(2026, 11, 20, 8, 0, tzinfo=timezone.utc),
            )
        )
        s.commit()

    result = notify_enrollment_created(session, service, row=row, enrollment=enrollment)
    session.commit()

    assert result.channel == "inbox"
    assert service._sender.calls == []
    assert len(_inbox_rows(tenant)) == 1


def test_template_turnover_sends_reminders_on_both_channel_kinds(tenant, session, service):
    """Two seats, one authorised and one not, in the same scan.

    A scan must be able to mix channels: the authorised member gets a subscribe
    message, the other one an inbox row, and both are recorded in the log with the
    channel that was actually used.
    """
    row = make_session_row(tenant, starts_at=NOW + timedelta(hours=24))
    add_enrollment(tenant, row, "contact-f01", "enrolled")
    add_enrollment(tenant, row, "contact-f02", "enrolled")
    with tenant.session() as s:
        s.add(
            SubscribeGrant(
                org_id="org-demo",
                site_id="site-demo",
                created_by="fixture",
                contact_id="contact-f01",
                template_key="class_reminder_24h",
                granted=True,
            )
        )
        s.commit()

    stats = scan_due_reminders(session, service, now=NOW)
    session.commit()

    assert stats.sent == 2
    assert len(service._sender.calls) == 1
    assert service._sender.calls[0][0] == "contact-f01"
    assert [r[0] for r in _inbox_rows(tenant)] == ["contact-f02"]
    with tenant.engine.connect() as conn:
        channels = dict(
            conn.execute(
                sa.text(
                    "select recipient_contact_id, channel from acad_notification_log"
                )
            ).all()
        )
    assert channels == {"contact-f01": "subscribe", "contact-f02": "inbox"}
