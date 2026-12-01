"""The six trigger points, as plain functions over an open session.

Each function is callable from a request handler (1, 2, 3, 5), from the
10-minute scheduler (4 and 6), or from a backfill script. They share one
contract: build a ``business_id`` that is stable for the thing being announced,
hand it to :meth:`NotificationService.notify`, and return the result. No
function invents the current time; the scans take ``now`` as an argument, which
is what makes the schedule testable without sleeping.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import AcademySession, CampApplication, Enrollment
from .service import NotificationService

#: Scan period of the scheduler, in minutes. The order fixes it at 10.
SCAN_INTERVAL_MINUTES = 10

#: Look-back for a due horizon. Twice the scan period, so a scheduler that
#: starts a minute late still sees the boundary; repeats are absorbed by the
#: unique key, never by the window.
LOOKBACK = timedelta(minutes=2 * SCAN_INTERVAL_MINUTES)

#: How long after the due moment a review invitation may still be issued.
REVIEW_LOOKBACK = timedelta(days=7)

#: Delay between the end of a class and the review invitation.
REVIEW_DELAY = timedelta(hours=2)

#: Only a member who actually holds a seat gets a reminder.
REMINDER_ELIGIBLE = ("enrolled", "approved")

#: Enrollment statuses that map onto the "registration result" trigger.
ENROLL_OUTCOME_BY_STATUS = {
    "enrolled": "enrolled",
    "waitlisted": "waitlisted",
    "pending_audit": "pending_audit",
}

CAMP_STAGE_ALIASES = {
    "interview": "interview",
    "interviewing": "interview",
    "admitted": "admitted",
    "accepted": "admitted",
    "rejected": "rejected",
    "not_admitted": "rejected",
}


@dataclass
class ScanStats:
    """Counters returned by a scan; the scheduler logs exactly these."""

    sessions_in_window: int = 0
    considered: int = 0
    sent: int = 0
    duplicates: int = 0
    skipped_status: int = 0
    per_template: dict[str, int] = field(default_factory=dict)

    def record(self, template_key: str, outcome: str) -> None:
        if outcome == "sent":
            self.sent += 1
            self.per_template[template_key] = self.per_template.get(template_key, 0) + 1
        else:
            self.duplicates += 1


def reminder_business_id(session_id, hours: int) -> str:
    """``<session id>:T-24h`` / ``<session id>:T-2h`` - one slot per horizon.

    The horizon has to be part of the key: with a bare session id the 24 hour
    and the 2 hour reminder would share one unique triple, and the second one
    would be swallowed as a duplicate of the first.
    """
    return "%s:T-%dh" % (session_id, hours)


def _session_context(row: AcademySession) -> dict[str, object]:
    return {
        "session_title": row.title,
        "starts_at": row.starts_at,
        "ends_at": row.ends_at,
    }


def notify_enrollment_created(
    session: Session,
    service: NotificationService,
    *,
    row: AcademySession,
    enrollment: Enrollment,
    remark: str | None = None,
):
    """Trigger 1: registration succeeded / waitlisted / queued for audit."""
    outcome = ENROLL_OUTCOME_BY_STATUS.get(enrollment.status)
    if outcome is None:
        raise ValueError("status has no registration outcome: " + enrollment.status)
    ctx = _session_context(row)
    ctx["outcome"] = outcome
    ctx["waitlist_no"] = enrollment.waitlist_no
    if remark:
        ctx["remark"] = remark
    return service.notify(
        session,
        template_key="enroll_success",
        business_id=str(enrollment.id),
        recipient_contact_id=enrollment.contact_id,
        org_id=enrollment.org_id,
        site_id=enrollment.site_id,
        context=ctx,
    )


def notify_enrollment_audit_result(
    session: Session,
    service: NotificationService,
    *,
    row: AcademySession,
    enrollment: Enrollment,
    passed: bool,
    remark: str | None = None,
):
    """Trigger 2: the registration audit passed or was rejected."""
    ctx = _session_context(row)
    ctx["audit_passed"] = bool(passed)
    if remark:
        ctx["remark"] = remark
    return service.notify(
        session,
        template_key="enroll_audit_result",
        business_id=str(enrollment.id),
        recipient_contact_id=enrollment.contact_id,
        org_id=enrollment.org_id,
        site_id=enrollment.site_id,
        context=ctx,
    )


def notify_waitlist_promoted(
    session: Session,
    service: NotificationService,
    *,
    row: AcademySession,
    enrollment: Enrollment,
    remark: str | None = None,
):
    """Trigger 3: a waitlisted member took a freed seat."""
    ctx = _session_context(row)
    if remark:
        ctx["remark"] = remark
    return service.notify(
        session,
        template_key="waitlist_promoted",
        business_id=str(enrollment.id),
        recipient_contact_id=enrollment.contact_id,
        org_id=enrollment.org_id,
        site_id=enrollment.site_id,
        context=ctx,
    )


def notify_camp_apply_result(
    session: Session,
    service: NotificationService,
    *,
    application: CampApplication,
    stage: str | None = None,
):
    """Trigger 5: interview / admitted / rejected.

    ``application.internal_reject_reason`` is deliberately not put into the
    context: an internal note must not reach the candidate, and the rejected
    branch of the renderer has no field that could carry it.
    """
    raw_stage = stage or application.stage
    mapped = CAMP_STAGE_ALIASES.get(raw_stage)
    if mapped is None:
        raise ValueError("stage has no notification mapping: " + str(raw_stage))
    ctx = {
        "camp_name": application.camp_code,
        "stage": mapped,
    }
    return service.notify(
        session,
        template_key="camp_apply_result",
        business_id=str(application.id),
        recipient_contact_id=application.contact_id,
        org_id=application.org_id,
        site_id=application.site_id,
        context=ctx,
    )


def _sessions_with_start_in(
    session: Session,
    *,
    after: datetime,
    up_to: datetime,
) -> list[AcademySession]:
    """Sessions whose ``starts_at`` lies in the half-open range ``(after, up_to]``."""
    stmt = (
        select(AcademySession)
        .where(
            AcademySession.deleted_at.is_(None),
            AcademySession.starts_at > after,
            AcademySession.starts_at <= up_to,
        )
        .order_by(AcademySession.starts_at)
    )
    return list(session.execute(stmt).scalars())


def scan_due_reminders(
    session: Session,
    service: NotificationService,
    *,
    now: datetime,
    lookback: timedelta = LOOKBACK,
) -> ScanStats:
    """Trigger 4: the 24 hour and 2 hour pre-class reminders.

    A horizon ``h`` is due for a session at ``due_at = starts_at - h``. The scan
    fires when ``due_at`` has been reached and is not older than the look-back:
    ``now - lookback < due_at <= now``. Rewritten on ``starts_at`` this is
    ``now + h - lookback < starts_at <= now + h`` - the range that
    :func:`_sessions_with_start_in` receives.

    With a 10 minute period and a 20 minute look-back the same horizon is seen by
    up to three consecutive scans; the first one owns the unique slot and the
    other two return ``duplicate`` without touching the sender. That is exactly
    the property the acceptance criterion asks for, and it is a property of the
    unique key rather than of the timing.
    """
    stats = ScanStats()
    for hours, template_key in ((24, "class_reminder_24h"), (2, "class_reminder_2h")):
        offset = timedelta(hours=hours)
        rows = _sessions_with_start_in(session, after=now + offset - lookback, up_to=now + offset)
        stats.sessions_in_window += len(rows)
        for row in rows:
            enrollments = session.execute(
                select(Enrollment).where(
                    Enrollment.session_id == row.id,
                    Enrollment.deleted_at.is_(None),
                )
            ).scalars()
            for enrollment in enrollments:
                if enrollment.status not in REMINDER_ELIGIBLE:
                    stats.skipped_status += 1
                    continue
                stats.considered += 1
                result = service.notify(
                    session,
                    template_key=template_key,
                    business_id=reminder_business_id(row.id, hours),
                    recipient_contact_id=enrollment.contact_id,
                    org_id=enrollment.org_id,
                    site_id=enrollment.site_id,
                    context=_session_context(row),
                    now=now,
                )
                stats.record(template_key, result.outcome)
    return stats


def scan_due_review_invites(
    session: Session,
    service: NotificationService,
    *,
    now: datetime,
    lookback: timedelta = REVIEW_LOOKBACK,
    delay: timedelta = REVIEW_DELAY,
) -> ScanStats:
    """Trigger 6: the review invitation, two hours after the class ends.

    The due moment is ``ends_at + delay``; the row qualifies when
    ``now - lookback < due_at <= now``. ``lookback`` defaults to a week so a
    scheduler that was down for a day still catches up, and a missed row is not
    lost forever.

    Only ``completed`` seats qualify. ``absent`` members are excluded by that
    status predicate, and the exclusion does not depend on the member being
    absent *from this class only* - a member who attended one class and skipped
    another simply has two seats with two statuses. ``business_id`` is the
    enrollment id: with the session id two seats in one class would collide on
    the unique triple and the second member would never be invited.
    """
    stats = ScanStats()
    after = now - delay - lookback
    up_to = now - delay
    stmt = (
        select(Enrollment, AcademySession)
        .join(AcademySession, Enrollment.session_id == AcademySession.id)
        .where(
            Enrollment.deleted_at.is_(None),
            AcademySession.deleted_at.is_(None),
            Enrollment.status == "completed",
            AcademySession.ends_at > after,
            AcademySession.ends_at <= up_to,
        )
        .order_by(AcademySession.ends_at)
    )
    rows = list(session.execute(stmt).all())
    stats.sessions_in_window = len({row.id for _, row in rows})
    for enrollment, row in rows:
        stats.considered += 1
        result = service.notify(
            session,
            template_key="review_invite",
            business_id=str(enrollment.id),
            recipient_contact_id=enrollment.contact_id,
            org_id=enrollment.org_id,
            site_id=enrollment.site_id,
            context=_session_context(row),
            now=now,
        )
        stats.record("review_invite", result.outcome)
    return stats


def scan_all(
    session: Session,
    service: NotificationService,
    *,
    now: datetime,
) -> dict[str, ScanStats]:
    """One scheduler tick: reminders first, then review invitations."""
    return {
        "reminders": scan_due_reminders(session, service, now=now),
        "review_invites": scan_due_review_invites(session, service, now=now),
    }
