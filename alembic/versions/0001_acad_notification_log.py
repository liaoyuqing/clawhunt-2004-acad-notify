"""academy notification tables

Revision ID: 0001_acad_notification_log
Revises:
Create Date: 2026-12-01

Creates the six tables this order needs. ``acad_notification_log`` carries the
unique constraint that makes a send happen at most once per
(template_key, business_id, recipient_contact_id), plus ``failure_reason`` so a
claim released by a failed send can be inspected and retried.

It is created as a UNIQUE *constraint* rather than a bare unique index because
the service inserts with ``ON CONFLICT ON CONSTRAINT
uq_acad_notification_log_once DO NOTHING``: PostgreSQL only accepts a constraint
name in that clause, and a plain unique index would force
``ON CONFLICT (columns)`` instead. A constraint brings the backing index with it,
so lookups by the same triple are still index-only.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001_acad_notification_log"
down_revision = None
branch_labels = None
depends_on = None


def _seven_fields() -> list[sa.Column]:
    """The seven columns every business table carries."""
    return [
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("org_id", sa.String(length=64), nullable=False),
        sa.Column("site_id", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def _indexes(table: str) -> None:
    """The two tenant indexes every table gets, by the same naming rule."""
    op.create_index("ix_" + table + "_org_id", table, ["org_id"])
    op.create_index("ix_" + table + "_site_id", table, ["site_id"])


def upgrade() -> None:
    op.create_table(
        "acad_session",
        *_seven_fields(),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
    )
    _indexes("acad_session")
    op.create_index("ix_acad_session_starts_at", "acad_session", ["starts_at"])

    op.create_table(
        "acad_enrollment",
        *_seven_fields(),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("contact_id", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("waitlist_no", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["session_id"], ["acad_session.id"], name="fk_acad_enrollment_session"),
        sa.UniqueConstraint("session_id", "contact_id", name="uq_acad_enrollment_session_contact"),
    )
    _indexes("acad_enrollment")
    op.create_index("ix_acad_enrollment_session_id", "acad_enrollment", ["session_id"])
    op.create_index("ix_acad_enrollment_contact_id", "acad_enrollment", ["contact_id"])

    op.create_table(
        "acad_camp_application",
        *_seven_fields(),
        sa.Column("camp_code", sa.String(length=64), nullable=False),
        sa.Column("contact_id", sa.String(length=64), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("internal_reject_reason", sa.Text(), nullable=True),
    )
    _indexes("acad_camp_application")
    op.create_index("ix_acad_camp_application_contact_id", "acad_camp_application", ["contact_id"])

    op.create_table(
        "acad_notification_log",
        *_seven_fields(),
        sa.Column("recipient_contact_id", sa.String(length=64), nullable=False),
        sa.Column("template_key", sa.String(length=64), nullable=False),
        sa.Column("business_id", sa.String(length=128), nullable=False),
        # NULL on purpose: a fresh row is only a lease, and the channel
        # (subscribe vs inbox) is unknown until the grant lookup runs.
        sa.Column("channel", sa.String(length=16), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.UniqueConstraint(
            "template_key",
            "business_id",
            "recipient_contact_id",
            name="uq_acad_notification_log_once",
        ),
    )
    _indexes("acad_notification_log")
    op.create_index(
        "ix_acad_notification_log_recipient_contact_id",
        "acad_notification_log",
        ["recipient_contact_id"],
    )
    op.create_index("ix_acad_notification_log_business_id", "acad_notification_log", ["business_id"])

    op.create_table(
        "acad_inbox_notification",
        *_seven_fields(),
        sa.Column("recipient_contact_id", sa.String(length=64), nullable=False),
        sa.Column("template_key", sa.String(length=64), nullable=False),
        sa.Column("business_id", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
    )
    _indexes("acad_inbox_notification")
    op.create_index(
        "ix_acad_inbox_notification_recipient_contact_id",
        "acad_inbox_notification",
        ["recipient_contact_id"],
    )

    op.create_table(
        "acad_subscribe_grant",
        *_seven_fields(),
        sa.Column("contact_id", sa.String(length=64), nullable=False),
        sa.Column("template_key", sa.String(length=64), nullable=False),
        sa.Column("granted", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("contact_id", "template_key", name="uq_acad_subscribe_grant"),
    )
    _indexes("acad_subscribe_grant")
    op.create_index("ix_acad_subscribe_grant_contact_id", "acad_subscribe_grant", ["contact_id"])


def downgrade() -> None:
    op.drop_table("acad_subscribe_grant")
    op.drop_table("acad_inbox_notification")
    op.drop_table("acad_notification_log")
    op.drop_table("acad_camp_application")
    op.drop_table("acad_enrollment")
    op.drop_table("acad_session")
