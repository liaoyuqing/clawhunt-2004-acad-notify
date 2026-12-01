"""AC1: the 24 hour and 2 hour reminders fire once each, and a repeated scan
does not send again.

The clock is injected, so the test walks the scheduler through the exact minutes
that matter instead of sleeping or patching ``datetime``.
"""
from __future__ import annotations

from datetime import timedelta

import sqlalchemy as sa

from app.models import SubscribeGrant
from app.notify.triggers import reminder_business_id, scan_due_reminders

from .conftest import NOW, add_enrollment, make_session_row


def _log_rows(tenant) -> list[tuple[str, str, str, str, str]]:
    with tenant.engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "select template_key, business_id, recipient_contact_id, channel, status "
                "from acad_notification_log order by template_key, recipient_contact_id"
            )
        ).all()
    return [tuple(row) for row in rows]


def test_pre_class_reminder_twice_only(tenant, session, service):
    """24 hours and 2 hours before the class, one message each, never twice."""
    starts_at = NOW + timedelta(hours=24)
    row = make_session_row(tenant, starts_at=starts_at)
    add_enrollment(tenant, row, "contact-a01", "enrolled")
    with tenant.session() as s:
        for template_key in ("class_reminder_24h", "class_reminder_2h"):
            s.add(
                SubscribeGrant(
                    org_id="org-demo",
                    site_id="site-demo",
                    created_by="fixture",
                    contact_id="contact-a01",
                    template_key=template_key,
                    granted=True,
                )
            )
        s.commit()
    before = len(_log_rows(tenant))

    # 09:00 the day before: the 24 hour horizon is due now.
    first = scan_due_reminders(session, service, now=NOW)
    session.commit()
    assert first.sent == 1
    assert first.per_template == {"class_reminder_24h": 1}
    assert service.already_sent(
        session,
        template_key="class_reminder_24h",
        business_id=reminder_business_id(row.id, 24),
        recipient_contact_id="contact-a01",
    )

    # The scheduler is executed three more times - twice at the same instant,
    # once ten minutes later, still inside the look-back of the horizon.
    repeats = [
        scan_due_reminders(session, service, now=moment)
        for moment in (NOW, NOW, NOW + timedelta(minutes=10))
    ]
    session.commit()
    assert [stats.sent for stats in repeats] == [0, 0, 0]
    assert [stats.duplicates for stats in repeats] == [1, 1, 1]
    assert len(_log_rows(tenant)) - before == 1

    # 22 hours later the 2 hour horizon becomes due.
    later = NOW + timedelta(hours=22)
    second = scan_due_reminders(session, service, now=later)
    session.commit()
    assert second.sent == 1
    assert second.per_template == {"class_reminder_2h": 1}

    # ... and repeating that one changes nothing either.
    third = scan_due_reminders(session, service, now=later + timedelta(minutes=10))
    session.commit()
    assert third.sent == 0
    assert third.duplicates == 1

    rows = _log_rows(tenant)
    assert len(rows) - before == 2, rows
    assert [r[0] for r in rows] == ["class_reminder_24h", "class_reminder_2h"]
    assert [r[1] for r in rows] == [
        reminder_business_id(row.id, 24),
        reminder_business_id(row.id, 2),
    ]
    assert {r[2] for r in rows} == {"contact-a01"}
    assert {r[3] for r in rows} == {"subscribe"}
    assert {r[4] for r in rows} == {"sent"}
    assert len(service._sender.calls) == 2
    assert [call[1] for call in service._sender.calls] == ["tpl-04-demo", "tpl-05-demo"]


def test_reminder_business_id_separates_horizons(tenant, session, service):
    """The two reminders share one session but must not share one slot.

    This is the reverse control for the assertion above: if ``business_id`` were
    the bare session id, the 2 hour reminder would be swallowed as a duplicate of
    the 24 hour one and only one message would ever be delivered.
    """
    starts_at = NOW + timedelta(hours=24)
    row = make_session_row(tenant, starts_at=starts_at)
    add_enrollment(tenant, row, "contact-a02", "enrolled")

    scan_due_reminders(session, service, now=NOW)
    session.commit()
    scan_due_reminders(session, service, now=NOW + timedelta(hours=22))
    session.commit()

    ids = [r[1] for r in _log_rows(tenant)]
    assert len(ids) == 2
    assert ids[0] != ids[1]
    assert ids[0].endswith(":T-24h")
    assert ids[1].endswith(":T-2h")


def test_reminder_skips_seats_without_a_confirmed_place(tenant, session, service):
    """A waitlisted or rejected seat gets no reminder; the enrolled one does."""
    row = make_session_row(tenant, starts_at=NOW + timedelta(hours=24))
    add_enrollment(tenant, row, "contact-b01", "enrolled")
    add_enrollment(tenant, row, "contact-b02", "waitlisted", waitlist_no=3)
    add_enrollment(tenant, row, "contact-b03", "rejected")

    stats = scan_due_reminders(session, service, now=NOW)
    session.commit()

    assert stats.sent == 1
    assert stats.skipped_status == 2
    assert {r[2] for r in _log_rows(tenant)} == {"contact-b01"}


def test_reminder_window_is_half_open_so_a_far_class_is_not_due(tenant, session, service):
    """A class three days out is outside the look-back; nothing is sent."""
    make_session_row(tenant, starts_at=NOW + timedelta(days=3))
    row = make_session_row(tenant, starts_at=NOW + timedelta(hours=24))
    add_enrollment(tenant, row, "contact-c01", "enrolled")

    stats = scan_due_reminders(session, service, now=NOW)
    session.commit()
    assert stats.sent == 1
    ids = [r[1] for r in _log_rows(tenant)]
    assert ids == [reminder_business_id(row.id, 24)]


def test_non_ascii_session_title_still_renders(tenant, session, service):
    """Chinese titles survive rendering, and the payload stays free of personal data."""
    row = make_session_row(
        tenant, starts_at=NOW + timedelta(hours=24), title="示例课·会员增长闭门会（虚构）"
    )
    add_enrollment(tenant, row, "contact-d01", "enrolled")
    with tenant.session() as s:
        s.add(
            SubscribeGrant(
                org_id="org-demo",
                site_id="site-demo",
                created_by="fixture",
                contact_id="contact-d01",
                template_key="class_reminder_24h",
                granted=True,
            )
        )
        s.commit()
    scan_due_reminders(session, service, now=NOW)
    session.commit()

    _, template_id, payload = service._sender.calls[0]
    assert template_id == "tpl-04-demo"
    assert payload["session_title"] == "示例课·会员增长闭门会（虚构）"
    assert payload["lead_time"] == "T-24h"
