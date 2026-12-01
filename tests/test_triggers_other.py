"""The remaining trigger points, plus the concurrency property of the unique key.

Triggers 1, 2, 3 and 5 are exercised here; trigger 4 and 6 live in their own
files next to the acceptance criteria they belong to.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from app.models import Enrollment
from app.notify.triggers import (
    notify_camp_apply_result,
    notify_enrollment_audit_result,
    notify_enrollment_created,
    notify_waitlist_promoted,
)

from .conftest import NOW, add_enrollment, make_session_row


def _log(tenant) -> list[tuple[str, str, str, str]]:
    with tenant.engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "select template_key, business_id, recipient_contact_id, channel "
                "from acad_notification_log order by template_key"
            )
        ).all()
    return [tuple(row) for row in rows]


@pytest.mark.parametrize(
    "status, expected_title, extra",
    [
        ("enrolled", "报名成功", None),
        ("waitlisted", "已进入候补", 2),
        ("pending_audit", "已提交，等待审核", None),
    ],
)
def test_registration_trigger_covers_the_three_outcomes(tenant, session, service, status, expected_title, extra):
    """Trigger 1 has three sub-cases and all three are reachable."""
    row = make_session_row(tenant, starts_at=NOW + timedelta(days=2))
    enrollment = add_enrollment(tenant, row, "contact-j01", status, waitlist_no=extra)

    result = notify_enrollment_created(session, service, row=row, enrollment=enrollment)
    session.commit()

    assert result.channel == "inbox"
    assert result.title == expected_title
    assert len(_log(tenant)) == 1
    if status == "waitlisted":
        assert result.payload["waitlist_no"] == "2"


def test_registration_trigger_is_idempotent_per_enrollment(tenant, session, service):
    """Calling trigger 1 twice writes one log row and one inbox row."""
    row = make_session_row(tenant, starts_at=NOW + timedelta(days=2))
    enrollment = add_enrollment(tenant, row, "contact-j02", "enrolled")

    first = notify_enrollment_created(session, service, row=row, enrollment=enrollment)
    second = notify_enrollment_created(session, service, row=row, enrollment=enrollment)
    session.commit()

    assert first.sent is True
    assert second.sent is False
    assert second.outcome == "duplicate"
    assert len(_log(tenant)) == 1
    with tenant.engine.connect() as conn:
        assert conn.execute(sa.text("select count(*) from acad_inbox_notification")).scalar_one() == 1


def test_audit_result_trigger_has_two_distinct_titles(tenant, session, service):
    """Trigger 2: passed and rejected are not the same message."""
    row = make_session_row(tenant, starts_at=NOW + timedelta(days=2))
    passed_enrollment = add_enrollment(tenant, row, "contact-k01", "pending_audit")
    rejected_enrollment = add_enrollment(tenant, row, "contact-k02", "pending_audit")

    ok = notify_enrollment_audit_result(
        session, service, row=row, enrollment=passed_enrollment, passed=True
    )
    no = notify_enrollment_audit_result(
        session, service, row=row, enrollment=rejected_enrollment, passed=False
    )
    session.commit()

    assert ok.title == "报名审核通过"
    assert no.title == "报名审核未通过"
    assert ok.payload["audit_result"] == "passed"
    assert no.payload["audit_result"] == "rejected"


def test_waitlist_promotion_is_its_own_template(tenant, session, service):
    """Trigger 3 does not reuse the registration template."""
    row = make_session_row(tenant, starts_at=NOW + timedelta(days=2))
    enrollment = add_enrollment(tenant, row, "contact-l01", "waitlisted", waitlist_no=1)

    notify_enrollment_created(session, service, row=row, enrollment=enrollment)
    notify_waitlist_promoted(session, service, row=row, enrollment=enrollment)
    session.commit()

    rows = _log(tenant)
    assert [r[0] for r in rows] == ["enroll_success", "waitlist_promoted"]
    assert {r[2] for r in rows} == {"contact-l01"}


def test_camp_application_outcomes_and_no_internal_reason(tenant, session, service):
    """Trigger 5 covers three stages and never leaks the internal note."""
    from app.models import CampApplication

    applications = []
    with tenant.session() as s:
        for index, stage in enumerate(("interview", "admitted", "rejected")):
            application = CampApplication(
                org_id="org-demo",
                site_id="site-demo",
                created_by="fixture",
                camp_code="示例训练营",
                contact_id="contact-m0%d" % (index + 1),
                stage=stage,
                internal_reject_reason="内部备注：行业不符" if stage == "rejected" else None,
            )
            s.add(application)
        s.commit()
    with tenant.engine.connect() as conn:
        rows = conn.execute(
            sa.text("select id, stage from acad_camp_application order by stage")
        ).all()
    assert len(rows) == 3

    titles = {}
    for application_id, stage in rows:
        with tenant.session() as s:
            application = s.get(CampApplication, application_id)
            result = notify_camp_apply_result(s, service, application=application)
            s.commit()
            titles[stage] = result.title
            assert "内部备注" not in " ".join(str(v) for v in result.payload.values())

    assert titles == {
        "admitted": "训练营申请已录取",
        "interview": "训练营申请进入面试",
        "rejected": "训练营申请未录取",
    }


def test_unique_key_rejects_a_second_insert_at_the_database_level(tenant, session, service):
    """Reverse control: the guarantee is in the schema, not only in the code.

    A raw insert that bypasses the service still cannot create a second row for
    the same (template_key, business_id, recipient). If this test ever passes
    with two rows, the constraint has been dropped and every idempotency claim in
    this delivery is void.
    """
    row = make_session_row(tenant, starts_at=NOW + timedelta(days=2))
    enrollment = add_enrollment(tenant, row, "contact-n01", "enrolled")
    notify_enrollment_created(session, service, row=row, enrollment=enrollment)
    session.commit()

    with pytest.raises(sa.exc.IntegrityError):
        with tenant.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "insert into acad_notification_log "
                    "(id, org_id, site_id, created_at, created_by, updated_at, "
                    " recipient_contact_id, template_key, business_id, channel, status) "
                    "values (gen_random_uuid(), 'org-demo', 'site-demo', now(), 'raw', now(), "
                    " 'contact-n01', 'enroll_success', :bid, 'inbox', 'sent')"
                ),
                {"bid": str(enrollment.id)},
            )


def test_claim_slot_reports_the_loser_without_an_exception(tenant, session):
    """``claim_slot`` returns False for the second caller instead of raising."""
    from app.notify.service import claim_slot

    first = claim_slot(
        session,
        template_key="review_invite",
        business_id="biz-1",
        recipient_contact_id="contact-o01",
        org_id="org-demo",
        site_id="site-demo",
    )
    second = claim_slot(
        session,
        template_key="review_invite",
        business_id="biz-1",
        recipient_contact_id="contact-o01",
        org_id="org-demo",
        site_id="site-demo",
    )
    session.commit()
    assert (first, second) == (True, False)


def test_unknown_status_and_stage_are_rejected_loudly(tenant, session, service):
    """An unmapped status is a programming error, not a silent skip."""
    row = make_session_row(tenant, starts_at=NOW + timedelta(days=2))
    enrollment = add_enrollment(tenant, row, "contact-p01", "cancelled")
    with pytest.raises(ValueError):
        notify_enrollment_created(session, service, row=row, enrollment=enrollment)


def test_soft_deleted_seat_is_not_reminded(tenant, session, service):
    """A cancelled seat that was soft deleted stops receiving reminders."""
    from datetime import datetime, timezone

    from app.notify.triggers import scan_due_reminders

    row = make_session_row(tenant, starts_at=NOW + timedelta(hours=24))
    enrollment = add_enrollment(tenant, row, "contact-q01", "enrolled")
    with tenant.session() as s:
        stored = s.get(Enrollment, enrollment.id)
        stored.deleted_at = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        s.commit()

    stats = scan_due_reminders(session, service, now=NOW)
    session.commit()
    assert stats.sent == 0
    assert _log(tenant) == []
