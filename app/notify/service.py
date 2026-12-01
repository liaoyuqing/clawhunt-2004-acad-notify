"""The one send path every trigger goes through.

Order of operations for a single notification:

1. claim the idempotency slot by inserting into ``acad_notification_log``; the
   unique index ``(template_key, business_id, recipient_contact_id)`` decides the
   winner, and ``ON CONFLICT DO NOTHING`` turns the loser into ``rowcount == 0``
   with no error raised;
2. resolve the subscribe grant from S3-MINI;
3. render, then reject any payload that carries personal data;
4. deliver on exactly one channel - subscribe message when granted, in-app
   notification when not - and stamp ``channel`` / ``status`` / ``sent_at``.

Step 1 runs before step 2 on purpose: two workers that scan the same minute both
insert, one of them gets ``rowcount == 0`` and returns ``duplicate`` without ever
calling the sender, so a retried job can not double-send even when the grant
lookup is slow.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from ..config import TEMPLATE_KEYS
from ..models import NotificationLog, utcnow
from ..pii import assert_no_pii
from ..templates import render
from .ports import InboxChannel, SubscribeSender, SubscribeStatusPort

CHANNEL_SUBSCRIBE = "subscribe"
CHANNEL_INBOX = "inbox"
STATUS_SENT = "sent"
STATUS_SKIPPED_DUPLICATE = "duplicate"


@dataclass(frozen=True)
class NotificationResult:
    """What happened for one (recipient, template, business) triple."""

    outcome: str
    channel: str | None
    title: str
    payload: Mapping[str, str]

    @property
    def sent(self) -> bool:
        return self.outcome == STATUS_SENT


def claim_slot(
    session: Session,
    *,
    template_key: str,
    business_id: str,
    recipient_contact_id: str,
    org_id: str,
    site_id: str,
    created_by: str = "acad-notify",
) -> bool:
    """Try to own the unique slot; True when this caller may send.

    ``on_conflict_do_nothing`` with the named constraint is used instead of a
    plain ``INSERT`` plus ``IntegrityError`` handling because in PostgreSQL an
    aborted statement poisons the surrounding transaction: catching the error
    would force a SAVEPOINT per row and still leave the caller to re-detect the
    winner. ``DO NOTHING`` keeps the transaction clean, is one statement, and
    reports the loss as ``rowcount == 0`` - which is exactly the signal needed.
    """
    if template_key not in TEMPLATE_KEYS:
        raise ValueError("unknown template_key: " + str(template_key))
    stmt = (
        pg_insert(NotificationLog)
        .values(
            org_id=org_id,
            site_id=site_id,
            created_by=created_by,
            recipient_contact_id=recipient_contact_id,
            template_key=template_key,
            business_id=business_id,
            channel="pending",
            status="pending",
        )
        .on_conflict_do_nothing(constraint="uq_acad_notification_log_once")
        .returning(NotificationLog.id)
    )
    claimed = session.execute(stmt).scalar_one_or_none()
    return claimed is not None


def _finish_slot(
    session: Session,
    *,
    template_key: str,
    business_id: str,
    recipient_contact_id: str,
    channel: str,
    status: str,
    sent_at: datetime | None,
) -> None:
    session.execute(
        update(NotificationLog)
        .where(
            NotificationLog.template_key == template_key,
            NotificationLog.business_id == business_id,
            NotificationLog.recipient_contact_id == recipient_contact_id,
        )
        .values(channel=channel, status=status, sent_at=sent_at, updated_at=utcnow())
    )


class NotificationService:
    """Fan-out point for all six trigger points.

    ``status_port`` answers whether the member authorised a template;
    ``subscribe_sender`` is the WeChat adapter; ``inbox`` is the S5-GW channel.
    Passing a sender that counts its calls is how the tests assert that an
    unauthorised member never triggers a subscribe call.
    """

    def __init__(
        self,
        *,
        template_ids: Mapping[str, str],
        status_port: SubscribeStatusPort,
        subscribe_sender: SubscribeSender,
        inbox: InboxChannel,
    ) -> None:
        missing = [key for key in TEMPLATE_KEYS if not template_ids.get(key)]
        if missing:
            raise ValueError("template id missing for key(s): " + ", ".join(missing))
        self._template_ids = dict(template_ids)
        self._status_port = status_port
        self._sender = subscribe_sender
        self._inbox = inbox

    def template_id_for(self, template_key: str) -> str:
        return self._template_ids[template_key]

    def notify(
        self,
        session: Session,
        *,
        template_key: str,
        business_id: str,
        recipient_contact_id: str,
        org_id: str,
        site_id: str,
        context: dict[str, Any] | None = None,
        created_by: str = "acad-notify",
    ) -> NotificationResult:
        """Send once, or report that someone else already owns the slot."""
        ctx = dict(context or {})
        title, payload = render(template_key, ctx)
        assert_no_pii(payload)
        claimed = claim_slot(
            session,
            template_key=template_key,
            business_id=business_id,
            recipient_contact_id=recipient_contact_id,
            org_id=org_id,
            site_id=site_id,
            created_by=created_by,
        )
        if not claimed:
            session.flush()
            return NotificationResult(
                outcome=STATUS_SKIPPED_DUPLICATE, channel=None, title=title, payload=payload
            )
        granted = self._status_port.get_subscribe_status(recipient_contact_id, template_key)
        if granted:
            self._sender.send(recipient_contact_id, self._template_ids[template_key], payload)
            channel = CHANNEL_SUBSCRIBE
        else:
            body = "；".join("%s：%s" % (k, v) for k, v in payload.items() if v)
            self._inbox.send(recipient_contact_id, template_key, business_id, title, body)
            channel = CHANNEL_INBOX
        sent_at = datetime.now(timezone.utc)
        _finish_slot(
            session,
            template_key=template_key,
            business_id=business_id,
            recipient_contact_id=recipient_contact_id,
            channel=channel,
            status=STATUS_SENT,
            sent_at=sent_at,
        )
        session.flush()
        return NotificationResult(outcome=STATUS_SENT, channel=channel, title=title, payload=payload)

    def already_sent(self, session: Session, *, template_key: str, business_id: str, recipient_contact_id: str) -> bool:
        """Read-side helper (used by the API and by the tests)."""
        stmt = select(NotificationLog.id).where(
            NotificationLog.template_key == template_key,
            NotificationLog.business_id == business_id,
            NotificationLog.recipient_contact_id == recipient_contact_id,
        )
        return session.execute(stmt).first() is not None
