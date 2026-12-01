"""SQLAlchemy 2 models.

Every business table carries the platform-wide seven columns: id (UUID),
org_id, site_id, created_at, created_by, updated_at, deleted_at.
Amounts are not used by this order, so no money column appears here.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    """Timezone-aware UTC now; every timestamp column is timezone aware."""
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """Declarative base for every model in this package."""


class SevenFieldMixin:
    """The seven columns the platform requires on every business table."""

    id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    site_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="system")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AcademySession(SevenFieldMixin, Base):
    """A class period (one lesson) that reminders and review invites point at."""

    __tablename__ = "acad_session"

    title: Mapped[str] = mapped_column(String(200), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_acad_session_starts_at", "starts_at"),)


class Enrollment(SevenFieldMixin, Base):
    """A member's seat in one class period.

    ``status`` values used by this order: ``enrolled``, ``waitlisted``,
    ``pending_audit``, ``approved``, ``rejected``, ``completed``, ``absent``,
    ``cancelled``.
    """

    __tablename__ = "acad_enrollment"

    session_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("acad_session.id"), nullable=False, index=True
    )
    contact_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    waitlist_no: Mapped[int | None] = mapped_column(nullable=True)

    __table_args__ = (
        UniqueConstraint("session_id", "contact_id", name="uq_acad_enrollment_session_contact"),
    )


class CampApplication(SevenFieldMixin, Base):
    """A bootcamp application; the audit result trigger reads its stage.

    ``internal_reject_reason`` is stored for staff only and must never reach a
    candidate-facing message - the renderer drops it for every stage.
    """

    __tablename__ = "acad_camp_application"

    camp_code: Mapped[str] = mapped_column(String(64), nullable=False)
    contact_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    internal_reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class NotificationLog(SevenFieldMixin, Base):
    """One row per delivered notification attempt that won the unique key.

    The uniqueness of ``(template_key, business_id, recipient_contact_id)`` is
    enforced by a real unique constraint, not only by application-side checks: two
    workers scanning at the same moment can both insert, and only one wins.

    The row doubles as the send lease. ``status`` walks pending -> sending ->
    sent, or ends at failed when the send raised. ``updated_at`` is the lease
    clock: a row stuck in pending/sending whose ``updated_at`` is older than
    ``CLAIM_TTL`` is reclaimed by the next scan, so a worker that dies between
    claiming and stamping costs one delayed send and never a lost message.
    """

    __tablename__ = "acad_notification_log"

    recipient_contact_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    template_key: Mapped[str] = mapped_column(String(64), nullable=False)
    business_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # NULL while the row is only a lease: the channel is not known until the
    # grant lookup says subscribe-or-inbox, so writing a channel here would mix
    # a delivery fact with a lease state. It is stamped once, at delivery.
    channel: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # pending -> sending -> sent, or failed when the send path raised. A row that
    # stops at pending/sending past CLAIM_TTL is a dead worker's lease and may be
    # taken over; failure_reason carries the exception summary (never personal data)
    # so an operator can see why a slot was released.
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "template_key",
            "business_id",
            "recipient_contact_id",
            name="uq_acad_notification_log_once",
        ),
        Index("ix_acad_notification_log_business", "business_id"),
    )


class InboxNotification(SevenFieldMixin, Base):
    """The in-app notification record written for every recipient.

    It doubles as the S5-GW stub: when the real gateway is wired in, the
    ``InboxChannel`` adapter posts here instead of inserting a row directly.
    """

    __tablename__ = "acad_inbox_notification"

    recipient_contact_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    template_key: Mapped[str] = mapped_column(String(64), nullable=False)
    business_id: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SubscribeGrant(SevenFieldMixin, Base):
    """One row per (contact, template) subscribe grant - the S3-MINI stub.

    The mini program writes a row when the member taps 允许; absence means the
    member never authorised that template, so no subscribe message may be sent.
    """

    __tablename__ = "acad_subscribe_grant"

    contact_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    template_key: Mapped[str] = mapped_column(String(64), nullable=False)
    granted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("contact_id", "template_key", name="uq_acad_subscribe_grant"),
    )
