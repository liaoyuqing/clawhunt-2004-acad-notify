"""AC3: an ``absent`` member receives no review invitation.

Both directions live in this file. The negative test alone would pass with a
scan that never sends anything, so the positive one asserts that a ``completed``
seat in the same class is invited exactly once.
"""
from __future__ import annotations

from datetime import timedelta

import sqlalchemy as sa

from app.notify.triggers import REVIEW_DELAY, scan_due_review_invites

from .conftest import NOW, add_enrollment, make_session_row


def _invited(tenant) -> list[str]:
    with tenant.engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "select recipient_contact_id from acad_notification_log "
                "where template_key = 'review_invite' order by recipient_contact_id"
            )
        ).all()
    return [row[0] for row in rows]


def _finished_class(tenant, ends_at):
    """A class that ended at *ends_at*, with one completed and one absent seat."""
    row = make_session_row(tenant, starts_at=ends_at - timedelta(hours=2), ends_at=ends_at)
    add_enrollment(tenant, row, "contact-g01", "completed")
    add_enrollment(tenant, row, "contact-g02", "absent")
    return row


def test_absent_student_no_review_invite(tenant, session, service):
    """Two hours after the class: the completed seat is invited, the absent one is not."""
    ends_at = NOW - REVIEW_DELAY
    _finished_class(tenant, ends_at)

    stats = scan_due_review_invites(session, service, now=NOW)
    session.commit()

    assert stats.considered == 1
    assert stats.sent == 1
    assert _invited(tenant) == ["contact-g01"]
    assert len(service._sender.calls) == 0  # no grant rows in this tenant
    assert service._sender.calls == []


def test_review_invite_goes_only_after_the_delay(tenant, session, service):
    """One hour after the class nothing is sent; two hours is the boundary."""
    ends_at = NOW - timedelta(hours=1)
    _finished_class(tenant, ends_at)

    early = scan_due_review_invites(session, service, now=NOW)
    session.commit()
    assert early.sent == 0
    assert _invited(tenant) == []

    boundary = scan_due_review_invites(session, service, now=ends_at + REVIEW_DELAY)
    session.commit()
    assert boundary.sent == 1
    assert _invited(tenant) == ["contact-g01"]


def test_review_invite_is_sent_once_per_seat(tenant, session, service):
    """Two seats in one class are two invitations; a replayed scan adds none.

    ``business_id`` is the enrollment id. With the session id both seats would
    share one unique triple and the second member would never be invited - the
    assertion ``== two contacts`` is what catches that mistake.
    """
    ends_at = NOW - timedelta(hours=3)
    row = make_session_row(tenant, starts_at=ends_at - timedelta(hours=2), ends_at=ends_at)
    add_enrollment(tenant, row, "contact-h01", "completed")
    add_enrollment(tenant, row, "contact-h02", "completed")

    first = scan_due_review_invites(session, service, now=NOW)
    session.commit()
    second = scan_due_review_invites(session, service, now=NOW + timedelta(minutes=10))
    session.commit()

    assert first.sent == 2
    assert second.sent == 0
    assert second.duplicates == 2
    assert _invited(tenant) == ["contact-h01", "contact-h02"]


def test_waitlisted_and_cancelled_seats_are_never_invited(tenant, session, service):
    """Only ``completed`` qualifies; every other status is filtered out."""
    ends_at = NOW - timedelta(hours=3)
    row = make_session_row(tenant, starts_at=ends_at - timedelta(hours=2), ends_at=ends_at)
    add_enrollment(tenant, row, "contact-i01", "completed")
    add_enrollment(tenant, row, "contact-i02", "cancelled")
    add_enrollment(tenant, row, "contact-i03", "enrolled")

    stats = scan_due_review_invites(session, service, now=NOW)
    session.commit()

    assert stats.considered == 1
    assert _invited(tenant) == ["contact-i01"]


def test_old_class_is_outside_the_lookback(tenant, session, service):
    """A class from a month ago is not swept by a fresh start of the scheduler."""
    _finished_class(tenant, NOW - timedelta(days=30))
    recent = _finished_class(tenant, NOW - timedelta(hours=3))

    stats = scan_due_review_invites(session, service, now=NOW)
    session.commit()

    assert stats.sent == 1
    assert _invited(tenant) == ["contact-g01"]
    with tenant.engine.connect() as conn:
        business_ids = [
            row[0]
            for row in conn.execute(
                sa.text("select business_id from acad_notification_log where template_key = 'review_invite'")
            ).all()
        ]
    assert len(business_ids) == 1
    with tenant.engine.connect() as conn:
        belongs_to_recent = conn.execute(
            sa.text(
                "select count(*) from acad_enrollment where cast(id as text) = :bid and session_id = :sid"
            ),
            {"bid": business_ids[0], "sid": str(recent.id)},
        ).scalar_one()
    assert belongs_to_recent == 1
