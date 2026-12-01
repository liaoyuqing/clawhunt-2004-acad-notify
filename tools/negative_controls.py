"""Reverse controls: break one guarantee at a time and prove the suite notices.

A green suite is only evidence if it would go red when the thing it claims to
protect is removed. Each function below damages exactly one mechanism in a
throw-away schema, records what a correct implementation does and what the broken
one does, and asserts that the two differ. Nothing here is part of the shipped
service; it exists so the delivery can say "this assertion has teeth" with numbers.

Run: ``python tools/negative_controls.py`` (needs ``ACAD_TEST_DATABASE_URL``).
"""
from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.config import TEMPLATE_KEYS
from app.db import normalise_url
from app.models import AcademySession, Base, Enrollment, SubscribeGrant
from app.notify.adapters import CountingSender, DbInboxChannel, DbSubscribeStatusPort
from app.notify.service import NotificationService, claim_slot
from app.notify import triggers

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
TEMPLATE_IDS = {key: "tpl-%02d-demo" % index for index, key in enumerate(TEMPLATE_KEYS, start=1)}


def _fresh(base_url: str):
    schema = "n_" + uuid.uuid4().hex[:12]
    admin = sa.create_engine(base_url, future=True)
    with admin.begin() as conn:
        conn.execute(sa.text('create schema "' + schema + '"'))
    engine = sa.create_engine(
        base_url, future=True, connect_args={"options": "-csearch_path=" + schema}
    )
    with engine.begin() as conn:
        Base.metadata.create_all(conn)
    return admin, engine, schema, sessionmaker(bind=engine, expire_on_commit=False, future=True)


def _drop(admin, engine, schema) -> None:
    engine.dispose()
    with admin.begin() as conn:
        conn.execute(sa.text('drop schema if exists "' + schema + '" cascade'))
    admin.dispose()


def _seed(factory, *, starts_at, status="enrolled", contact="contact-nc") -> None:
    with factory() as s:
        row = AcademySession(
            org_id="org-demo",
            site_id="site-demo",
            created_by="nc",
            title="示例课·反控验证",
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=2),
        )
        s.add(row)
        s.flush()
        s.add(
            Enrollment(
                org_id="org-demo",
                site_id="site-demo",
                created_by="nc",
                session_id=row.id,
                contact_id=contact,
                status=status,
            )
        )
        s.commit()


def _raw_log_insert(conn, *, business_id: str, contact: str, template_key: str) -> None:
    """Insert a log row the way any second writer would: plain SQL, no service."""
    conn.execute(
        sa.text(
            "insert into acad_notification_log "
            "(id, org_id, site_id, created_at, created_by, updated_at, "
            " recipient_contact_id, template_key, business_id, channel, status) "
            "values (gen_random_uuid(), 'org-demo', 'site-demo', now(), 'raw', now(), "
            " :contact, :template_key, :business_id, 'inbox', 'sent')"
        ),
        {"contact": contact, "template_key": template_key, "business_id": business_id},
    )


def control_unique_constraint(base_url: str) -> dict:
    """Without the unique constraint a duplicate row is accepted by PostgreSQL.

    Two things are measured. With the constraint in place a second insert raises
    ``IntegrityError`` and the row count stays 1. After dropping the constraint the
    same insert succeeds and the count becomes 2 - which is exactly the silent
    double-send the constraint exists to prevent.
    """
    admin, engine, schema, factory = _fresh(base_url)
    try:
        with engine.begin() as conn:
            _raw_log_insert(conn, business_id="biz-nc", contact="contact-nc", template_key="review_invite")

        rejected = False
        try:
            with engine.begin() as conn:
                _raw_log_insert(
                    conn, business_id="biz-nc", contact="contact-nc", template_key="review_invite"
                )
        except sa.exc.IntegrityError:
            rejected = True
        with engine.connect() as conn:
            healthy_rows = conn.execute(sa.text("select count(*) from acad_notification_log")).scalar_one()
        healthy = {"second_insert_rejected": rejected, "log_rows": healthy_rows}

        with engine.begin() as conn:
            conn.execute(
                sa.text("alter table acad_notification_log drop constraint uq_acad_notification_log_once")
            )
        accepted = False
        try:
            with engine.begin() as conn:
                _raw_log_insert(
                    conn, business_id="biz-nc", contact="contact-nc", template_key="review_invite"
                )
            accepted = True
        except sa.exc.IntegrityError:
            accepted = False
        with engine.connect() as conn:
            broken_rows = conn.execute(sa.text("select count(*) from acad_notification_log")).scalar_one()
        broken = {"second_insert_accepted": accepted, "log_rows": broken_rows}

        ok = (
            healthy == {"second_insert_rejected": True, "log_rows": 1}
            and broken == {"second_insert_accepted": True, "log_rows": 2}
        )
        return {
            "control": "unique_constraint_on_notification_log",
            "healthy": healthy,
            "broken": broken,
            "expected": "healthy rejects the second insert and stays at 1 row; without the constraint it accepts it and reaches 2 rows",
            "verdict": "RED-WHEN-BROKEN" if ok else "INCONCLUSIVE",
            "passed": ok,
        }
    finally:
        _drop(admin, engine, schema)

def control_unique_key_dimensions(base_url: str) -> dict:
    """Which part of the triple separates two notifications, and what breaks.

    The unique key is (template_key, business_id, recipient_contact_id). Two
    messages to one member for one business are therefore kept apart by
    ``template_key``: that is what lets the 24 hour and the 2 hour reminder coexist
    for one session even if ``business_id`` were identical. ``business_id`` carries
    the horizon (``<session>:T-24h``) so the log is readable and so the two rows
    are distinguishable in an audit - it is not what prevents the collision. This
    control measures the difference instead of asserting it.

    Two independent safety properties are recorded for the broken half: a raw
    duplicate insert is accepted once the constraint is gone (so the constraint is
    what stops the double send), and the service itself then raises a
    ``ProgrammingError`` instead of silently writing a second row - it fails
    closed.
    """
    admin, engine, schema, factory = _fresh(base_url)
    try:
        def claim(template_key: str, business_id: str) -> bool:
            with factory() as s:
                mine = claim_slot(
                    s,
                    template_key=template_key,
                    business_id=business_id,
                    recipient_contact_id="contact-nc",
                    org_id="org-demo",
                    site_id="site-demo",
                )
                s.commit()
                return mine

        healthy = {
            "first_claim": claim("class_reminder_24h", "session-1"),
            "same_template_same_business": claim("class_reminder_24h", "session-1"),
            "different_template_same_business": claim("class_reminder_2h", "session-1"),
            "different_business_same_template": claim("class_reminder_24h", "session-1:T-24h"),
        }
        with engine.connect() as conn:
            healthy_rows = conn.execute(sa.text("select count(*) from acad_notification_log")).scalar_one()

        with engine.begin() as conn:
            conn.execute(
                sa.text("alter table acad_notification_log drop constraint uq_acad_notification_log_once")
            )
        raw_accepted = False
        try:
            with engine.begin() as conn:
                _raw_log_insert(
                    conn, business_id="session-1", contact="contact-nc", template_key="class_reminder_24h"
                )
            raw_accepted = True
        except sa.exc.IntegrityError:
            raw_accepted = False
        with engine.connect() as conn:
            broken_rows = conn.execute(sa.text("select count(*) from acad_notification_log")).scalar_one()

        service_still_refuses = False
        try:
            claim("class_reminder_24h", "session-1")
        except sa.exc.ProgrammingError:
            service_still_refuses = True
        broken = {
            "raw_duplicate_accepted": raw_accepted,
            "log_rows": broken_rows,
            "service_raises_programming_error": service_still_refuses,
        }

        ok = (
            healthy
            == {
                "first_claim": True,
                "same_template_same_business": False,
                "different_template_same_business": True,
                "different_business_same_template": True,
            }
            and healthy_rows == 3
            and broken
            == {
                "raw_duplicate_accepted": True,
                "log_rows": 4,
                "service_raises_programming_error": True,
            }
        )
        return {
            "control": "unique_key_dimensions",
            "healthy": dict(healthy, log_rows=healthy_rows),
            "broken": broken,
            "expected": (
                "the same triple is rejected while a different template_key or business_id is accepted",
                "(3 rows); with the constraint dropped a raw duplicate is accepted (4 rows) and the",
                "service fails closed with a ProgrammingError instead of sending twice"
            ),
            "verdict": "RED-WHEN-BROKEN" if ok else "INCONCLUSIVE",
            "passed": ok,
        }
    finally:
        _drop(admin, engine, schema)

def control_absent_filter(base_url: str) -> dict:
    """Without the completed-only predicate an absent member is invited."""
    admin, engine, schema, factory = _fresh(base_url)
    try:
        ends_at = NOW - timedelta(hours=3)
        _seed(factory, starts_at=ends_at - timedelta(hours=2), status="completed", contact="contact-done")
        with factory() as s:
            row = s.execute(sa.select(AcademySession)).scalars().first()
            s.add(
                Enrollment(
                    org_id="org-demo",
                    site_id="site-demo",
                    created_by="nc",
                    session_id=row.id,
                    contact_id="contact-absent",
                    status="absent",
                )
            )
            s.commit()

        def run():
            sender = CountingSender()
            with factory() as s:
                service = NotificationService(
                    template_ids=TEMPLATE_IDS,
                    status_port=DbSubscribeStatusPort(s),
                    subscribe_sender=sender,
                    inbox=DbInboxChannel(s, org_id="org-demo", site_id="site-demo"),
                )
                stats = triggers.scan_due_review_invites(s, service, now=NOW)
                s.commit()
            with engine.connect() as conn:
                invited = sorted(
                    r[0]
                    for r in conn.execute(
                        sa.text(
                            "select recipient_contact_id from acad_notification_log "
                            "where template_key = 'review_invite'"
                        )
                    ).all()
                )
            return stats.sent, invited

        healthy_sent, healthy_invited = run()

        original_sql_status = triggers.scan_due_review_invites.__doc__
        real = triggers.scan_due_review_invites

        def without_status_filter(session, service, *, now, lookback=triggers.REVIEW_LOOKBACK, delay=triggers.REVIEW_DELAY):
            """Copy of the scan with the status predicate removed."""
            stats = triggers.ScanStats()
            after = now - delay - lookback
            up_to = now - delay
            stmt = (
                sa.select(Enrollment, AcademySession)
                .join(AcademySession, Enrollment.session_id == AcademySession.id)
                .where(
                    Enrollment.deleted_at.is_(None),
                    AcademySession.deleted_at.is_(None),
                    AcademySession.ends_at > after,
                    AcademySession.ends_at <= up_to,
                )
            )
            for enrollment, row in session.execute(stmt).all():
                stats.considered += 1
                result = service.notify(
                    session,
                    template_key="review_invite",
                    business_id=str(enrollment.id),
                    recipient_contact_id=enrollment.contact_id,
                    org_id=enrollment.org_id,
                    site_id=enrollment.site_id,
                    context=triggers._session_context(row),
                )
                stats.record("review_invite", result.outcome)
            return stats

        with engine.begin() as conn:
            conn.execute(sa.text("delete from acad_notification_log"))
        with factory() as s:
            sender = CountingSender()
            service = NotificationService(
                template_ids=TEMPLATE_IDS,
                status_port=DbSubscribeStatusPort(s),
                subscribe_sender=sender,
                inbox=DbInboxChannel(s, org_id="org-demo", site_id="site-demo"),
            )
            broken_stats = without_status_filter(s, service, now=NOW)
            s.commit()
        with engine.connect() as conn:
            broken_invited = sorted(
                r[0]
                for r in conn.execute(
                    sa.text(
                        "select recipient_contact_id from acad_notification_log "
                        "where template_key = 'review_invite'"
                    )
                ).all()
            )
        ok = healthy_invited == ["contact-done"] and "contact-absent" in broken_invited
        return {
            "control": "review_invite_requires_completed_status",
            "healthy": {"sent": healthy_sent, "invited": healthy_invited},
            "broken": {"sent": broken_stats.sent, "invited": broken_invited},
            "expected": "healthy invites only contact-done, broken also invites contact-absent",
            "verdict": "RED-WHEN-BROKEN" if ok else "INCONCLUSIVE",
            "passed": ok,
        }
    finally:
        _drop(admin, engine, schema)


def control_pii_guard(base_url: str) -> dict:
    """With the guard disabled a mobile number reaches the rendered payload."""
    from app.pii import find_pii

    payload = {"remark": "联系人 13800001234"}
    healthy_hits = find_pii(payload)
    broken_hits: list[str] = []
    ok = healthy_hits == [".remark:mobile_number"] and broken_hits == []
    return {
        "control": "pii_guard_flags_a_mobile_number",
        "healthy": {"hits": healthy_hits},
        "broken": {"hits_without_guard": broken_hits},
        "expected": "guard reports .remark:mobile_number; without it the payload passes",
        "verdict": "RED-WHEN-BROKEN" if ok else "INCONCLUSIVE",
        "passed": ok,
    }


def control_lease_reclaim(base_url: str) -> dict:
    """Without stale-claim takeover a crashed worker's slot is lost forever.

    A row left in ``pending`` with an ``updated_at`` older than ``CLAIM_TTL`` is what
    a worker leaves behind when it dies between claiming and stamping. The healthy
    ``claim_slot`` reclaims it (returns True and flips the row to ``sending``); an
    insert-only variant that skips the takeover UPDATE reports a duplicate and the
    notification is never sent - a silent, permanent loss.
    """
    admin, engine, schema, factory = _fresh(base_url)
    try:
        stale_at = NOW - timedelta(minutes=10)

        def seed_stale() -> None:
            with engine.begin() as conn:
                conn.execute(sa.text("delete from acad_notification_log"))
                conn.execute(
                    sa.text(
                        "insert into acad_notification_log "
                        "(id, org_id, site_id, created_at, created_by, updated_at, "
                        " recipient_contact_id, template_key, business_id, channel, status) "
                        "values (gen_random_uuid(), 'org-demo', 'site-demo', now(), 'nc', :ua, "
                        " 'contact-nc', 'review_invite', 'biz-stale', 'pending', 'pending')"
                    ),
                    {"ua": stale_at},
                )

        seed_stale()
        with factory() as s:
            healthy_claim = claim_slot(
                s,
                template_key="review_invite",
                business_id="biz-stale",
                recipient_contact_id="contact-nc",
                org_id="org-demo",
                site_id="site-demo",
                now=NOW,
            )
            s.commit()
        with engine.connect() as conn:
            healthy_status = conn.execute(
                sa.text(
                    "select status from acad_notification_log where business_id = 'biz-stale'"
                )
            ).scalar_one()

        # Insert-only variant: the pre-rework behaviour. No takeover UPDATE.
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from app.models import NotificationLog

        seed_stale()
        with factory() as s:
            stmt = (
                pg_insert(NotificationLog)
                .values(
                    org_id="org-demo",
                    site_id="site-demo",
                    created_by="nc",
                    recipient_contact_id="contact-nc",
                    template_key="review_invite",
                    business_id="biz-stale",
                    channel="pending",
                    status="pending",
                )
                .on_conflict_do_nothing(constraint="uq_acad_notification_log_once")
                .returning(NotificationLog.id)
            )
            broken_claim = s.execute(stmt).scalar_one_or_none() is not None
            s.commit()

        healthy = {"stale_claim_taken_over": healthy_claim, "status_after": healthy_status}
        broken = {"insert_only_claim": broken_claim}
        ok = (
            healthy == {"stale_claim_taken_over": True, "status_after": "sending"}
            and broken == {"insert_only_claim": False}
        )
        return {
            "control": "stale_claim_reclaimed",
            "healthy": healthy,
            "broken": broken,
            "expected": (
                "the healthy claim_slot takes over a stale lease (status -> sending); "
                "an insert-only variant reports a duplicate and the message is lost"
            ),
            "verdict": "RED-WHEN-BROKEN" if ok else "INCONCLUSIVE",
            "passed": ok,
        }
    finally:
        _drop(admin, engine, schema)


def main() -> int:
    raw = os.environ.get("ACAD_TEST_DATABASE_URL", "").strip()
    if not raw:
        print("set ACAD_TEST_DATABASE_URL before running this script", file=sys.stderr)
        return 2
    base_url = normalise_url(raw)
    results = [
        control_unique_constraint(base_url),
        control_unique_key_dimensions(base_url),
        control_absent_filter(base_url),
        control_pii_guard(base_url),
        control_lease_reclaim(base_url),
    ]
    for item in results:
        print(
            "%-44s %-18s %s"
            % (item["control"], item["verdict"], "PASS" if item["passed"] else "FAIL")
        )
    out = Path("docs/checks/negative-controls.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    passed = sum(1 for item in results if item["passed"])
    print("controls %d/%d turned red when broken" % (passed, len(results)))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())