"""A readable end-to-end walkthrough against a real database.

The tests assert; this script narrates. It prints the sequence a reviewer would
otherwise have to reconstruct from a test report: a class 24 hours out, one member
who authorised the template and one who did not, three scheduler runs, then a
finished class with a completed and an absent seat.

Run: ``python samples/demo_walkthrough.py`` (needs ``ACAD_DATABASE_URL``).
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
from app.notify.service import NotificationService
from app.notify.triggers import scan_due_reminders, scan_due_review_invites

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
TEMPLATE_IDS = {key: "tpl-%02d-demo" % index for index, key in enumerate(TEMPLATE_KEYS, start=1)}


def main() -> int:
    raw = os.environ.get("ACAD_DATABASE_URL", "").strip()
    if not raw:
        print("set ACAD_DATABASE_URL before running this sample", file=sys.stderr)
        return 2
    base_url = normalise_url(raw)
    schema = "demo_" + uuid.uuid4().hex[:8]
    admin = sa.create_engine(base_url, future=True)
    with admin.begin() as conn:
        conn.execute(sa.text('create schema "' + schema + '"'))
    engine = sa.create_engine(base_url, future=True, connect_args={"options": "-csearch_path=" + schema})
    with engine.begin() as conn:
        Base.metadata.create_all(conn)
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    sender = CountingSender()

    def service_for(session):
        return NotificationService(
            template_ids=TEMPLATE_IDS,
            status_port=DbSubscribeStatusPort(session),
            subscribe_sender=sender,
            inbox=DbInboxChannel(session, org_id="org-demo", site_id="site-demo"),
        )

    with factory() as s:
        class_row = AcademySession(
            org_id="org-demo",
            site_id="site-demo",
            created_by="sample",
            title="示例课·招商谈判工作坊",
            starts_at=NOW + timedelta(hours=24),
            ends_at=NOW + timedelta(hours=26),
        )
        s.add(class_row)
        s.flush()
        s.add_all(
            [
                Enrollment(
                    org_id="org-demo",
                    site_id="site-demo",
                    created_by="sample",
                    session_id=class_row.id,
                    contact_id="contact-demo-a",
                    status="enrolled",
                ),
                Enrollment(
                    org_id="org-demo",
                    site_id="site-demo",
                    created_by="sample",
                    session_id=class_row.id,
                    contact_id="contact-demo-b",
                    status="enrolled",
                ),
                SubscribeGrant(
                    org_id="org-demo",
                    site_id="site-demo",
                    created_by="sample",
                    contact_id="contact-demo-a",
                    template_key="class_reminder_24h",
                    granted=True,
                ),
            ]
        )
        s.commit()
        session_id = class_row.id

    print("class starts at", (NOW + timedelta(hours=24)).isoformat())
    print("contact-demo-a authorised the 24h template; contact-demo-b did not")

    for attempt in range(1, 4):
        with factory() as s:
            stats = scan_due_reminders(s, service_for(s), now=NOW)
            s.commit()
        print(
            "scan %d: sent=%d duplicates=%d per_template=%s"
            % (attempt, stats.sent, stats.duplicates, json.dumps(stats.per_template))
        )

    with engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "select template_key, business_id, recipient_contact_id, channel from acad_notification_log "
                "order by template_key, recipient_contact_id"
            )
        ).all()
    print("notification_log rows:", len(rows))
    for row in rows:
        print("  ", row[0], row[1], row[2], row[3])
    print("subscribe sender calls:", len(sender.calls))

    # A second class 24 hours out whose worker claimed the slot and then died:
    # the row is left pending with an old updated_at. The next scan must reclaim
    # the lease and deliver, instead of treating the row as a duplicate forever.
    with factory() as s:
        crashed = AcademySession(
            org_id="org-demo",
            site_id="site-demo",
            created_by="sample",
            title="示例课·客户成功方法论",
            starts_at=NOW + timedelta(hours=24),
            ends_at=NOW + timedelta(hours=26),
        )
        s.add(crashed)
        s.flush()
        s.add(
            Enrollment(
                org_id="org-demo",
                site_id="site-demo",
                created_by="sample",
                session_id=crashed.id,
                contact_id="contact-demo-e",
                status="enrolled",
            )
        )
        s.commit()
        crashed_business_id = "%s:T-24h" % crashed.id
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "insert into acad_notification_log "
                "(id, org_id, site_id, created_at, created_by, updated_at, "
                " recipient_contact_id, template_key, business_id, channel, status) "
                "values (gen_random_uuid(), 'org-demo', 'site-demo', now(), 'sample', :ua, "
                " 'contact-demo-e', 'class_reminder_24h', :bid, 'pending', 'pending')"
            ),
            {"ua": NOW - timedelta(minutes=10), "bid": crashed_business_id},
        )
    with factory() as s:
        lease_stats = scan_due_reminders(s, service_for(s), now=NOW)
        s.commit()
    with engine.connect() as conn:
        lease_status = conn.execute(
            sa.text("select status from acad_notification_log where business_id = :bid"),
            {"bid": crashed_business_id},
        ).scalar_one()
    print("stale claim reclaimed: sent=%d status=%s" % (lease_stats.sent, lease_status))

    ends_at = NOW - timedelta(hours=3)
    with factory() as s:
        finished = AcademySession(
            org_id="org-demo",
            site_id="site-demo",
            created_by="sample",
            title="示例课·会员运营复盘",
            starts_at=ends_at - timedelta(hours=2),
            ends_at=ends_at,
        )
        s.add(finished)
        s.flush()
        s.add_all(
            [
                Enrollment(
                    org_id="org-demo",
                    site_id="site-demo",
                    created_by="sample",
                    session_id=finished.id,
                    contact_id="contact-demo-c",
                    status="completed",
                ),
                Enrollment(
                    org_id="org-demo",
                    site_id="site-demo",
                    created_by="sample",
                    session_id=finished.id,
                    contact_id="contact-demo-d",
                    status="absent",
                ),
            ]
        )
        s.commit()

    with factory() as s:
        review_stats = scan_due_review_invites(s, service_for(s), now=NOW)
        s.commit()
    with engine.connect() as conn:
        invited = [
            row[0]
            for row in conn.execute(
                sa.text(
                    "select recipient_contact_id from acad_notification_log "
                    "where template_key = 'review_invite' order by recipient_contact_id"
                )
            ).all()
        ]
    print("review invites sent:", review_stats.sent, "to", invited)

    engine.dispose()
    with admin.begin() as conn:
        conn.execute(sa.text('drop schema if exists "' + schema + '" cascade'))
    admin.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
