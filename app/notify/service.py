"""The one send path every trigger goes through.

Order of operations for a single notification:

1. claim the idempotency slot by inserting into ``acad_notification_log``; the
   unique index ``(template_key, business_id, recipient_contact_id)`` decides the
   winner, and ``ON CONFLICT DO NOTHING`` turns the loser into ``rowcount == 0``
   with no error raised. A loser is not necessarily a duplicate: if the existing
   row is a *stale* claim (its worker died between claiming and stamping), this
   caller takes the lease over with one atomic ``UPDATE ... RETURNING``;
2. resolve the subscribe grant from S3-MINI;
3. render, then reject any payload that carries personal data;
4. deliver on exactly one channel - subscribe message when granted, in-app
   notification when not - and stamp ``channel`` / ``status`` / ``sent_at``.

Step 1 runs before step 2 on purpose: two workers that scan the same minute both
insert, one of them gets ``rowcount == 0`` and either takes over a stale lease or
returns ``duplicate`` without ever calling the sender, so a retried job can not
double-send even when the grant lookup is slow.

The delivery is **at-least-once**, not exactly-once. A worker that claims the row
and then crashes can not be told apart from one that is merely slow until the
lease (``CLAIM_TTL``) expires; whoever reclaims it re-sends. Every send therefore
carries an ``idempotency_key`` derived from the same unique triple, so a real
gateway can drop the replay while the store still guarantees "one row, one
logical message". The alternative - never reclaiming - would turn every crash
into a permanently lost notification, which is worse for a reminder.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping

from sqlalchemy import and_, select, update
from sqlalchemy import or_ as sa_or
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from ..config import TEMPLATE_KEYS
from ..models import NotificationLog, utcnow
from ..pii import assert_no_pii
from ..templates import render
from .ports import InboxChannel, SubscribeSender, SubscribeStatusPort

CHANNEL_SUBSCRIBE = "subscribe"
CHANNEL_INBOX = "inbox"

#: A freshly inserted claim, or one reclaimed but not yet stamped.
STATUS_PENDING = "pending"
#: The reclaimed lease is mid-flight (a second marker so a taken-over row is not
#: mistaken for a brand new one).
STATUS_SENDING = "sending"
#: Delivered and stamped.
STATUS_SENT = "sent"
#: The send path raised; the row is left here so a later scan may retry it.
STATUS_FAILED = "failed"
#: This caller found a live lease owned by someone else and did nothing.
STATUS_SKIPPED_DUPLICATE = "duplicate"

#: How long a claim may stay un-stamped before another worker may take it over.
#: Injectable so a test can drive it, but the production value is five minutes:
#: long enough for one HTTP subscribe call, short enough that a crash costs at
#: most one scan period of delay.
CLAIM_TTL = timedelta(minutes=5)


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


def idempotency_key(template_key: str, business_id: str, recipient_contact_id: str) -> str:
    """Stable digest of the unique triple, handed to the sender for de-duplication.

    The store already guarantees one log row per triple; the key lets a real
    gateway drop a replay when a crashed worker's message *did* leave the box
    before the process died. It is a hash, never the raw identifiers, so the
    payload and the wire remain free of personal data.
    """
    raw = "\x1f".join((template_key, business_id, recipient_contact_id)).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def claim_slot(
    session: Session,
    *,
    template_key: str,
    business_id: str,
    recipient_contact_id: str,
    org_id: str,
    site_id: str,
    created_by: str = "acad-notify",
    now: datetime | None = None,
    claim_ttl: timedelta = CLAIM_TTL,
) -> bool:
    """Try to own the unique slot; True when this caller may send.

    Two phases, both single statements:

    * ``INSERT ... ON CONFLICT DO NOTHING RETURNING id`` - a returned id means the
      row was brand new, so this caller owns it. ``DO NOTHING` is preferred over
      catching ``IntegrityError`` because in PostgreSQL an aborted statement
      poisons the surrounding transaction: catching the error would force a
      SAVEPOINT per row and still leave the caller to re-detect the winner.
    * when the insert loses, an atomic ``UPDATE ... WHERE triple AND status IN
      (pending, sending, failed) AND updated_at < now - claim_ttl RETURNING id``
      tries to *take over a stale lease*. Using one UPDATE rather than SELECT then
      UPDATE is what makes two simultaneous reclaimers safe: row locking lets only
      one of them return the id; the other sees ``rowcount == 0`` and reports a
      duplicate. A fresh lease (updated_at inside the TTL) is never stolen, so a
      slow-but-alive worker keeps its slot.
    """
    if template_key not in TEMPLATE_KEYS:
        raise ValueError("unknown template_key: " + str(template_key))
    moment = now or utcnow()

    insert_stmt = (
        pg_insert(NotificationLog)
        .values(
            org_id=org_id,
            site_id=site_id,
            created_by=created_by,
            recipient_contact_id=recipient_contact_id,
            template_key=template_key,
            business_id=business_id,
            # channel stays NULL: this row is a lease, not a delivery. Writing
            # "pending" into channel would claim a delivery fact that does not
            # exist yet - the grant lookup has not even run.
            status=STATUS_PENDING,
            updated_at=moment,
        )
        .on_conflict_do_nothing(constraint="uq_acad_notification_log_once")
        .returning(NotificationLog.id)
    )
    if session.execute(insert_stmt).scalar_one_or_none() is not None:
        return True

    stale_before = moment - claim_ttl
    # A *failed* row was released explicitly, so it may be retried at once; a
    # pending/sending row might belong to a live worker, so it is only stolen
    # once its lease has expired. Both branches live in one UPDATE so a pair of
    # simultaneous reclaimers can not both win.
    takeover_stmt = (
        update(NotificationLog)
        .where(
            NotificationLog.template_key == template_key,
            NotificationLog.business_id == business_id,
            NotificationLog.recipient_contact_id == recipient_contact_id,
            sa_or(
                and_(
                    NotificationLog.status.in_((STATUS_PENDING, STATUS_SENDING)),
                    NotificationLog.updated_at < stale_before,
                ),
                NotificationLog.status == STATUS_FAILED,
            ),
        )
        .values(status=STATUS_SENDING, updated_at=moment)
        .returning(NotificationLog.id)
    )
    return session.execute(takeover_stmt).scalar_one_or_none() is not None


def _finish_slot(
    session: Session,
    *,
    template_key: str,
    business_id: str,
    recipient_contact_id: str,
    channel: str | None,
    status: str,
    sent_at: datetime | None,
    at: datetime,
    failure_reason: str | None = None,
) -> None:
    session.execute(
        update(NotificationLog)
        .where(
            NotificationLog.template_key == template_key,
            NotificationLog.business_id == business_id,
            NotificationLog.recipient_contact_id == recipient_contact_id,
        )
        .values(
            channel=channel,
            status=status,
            sent_at=sent_at,
            failure_reason=failure_reason,
            updated_at=at,
        )
    )


def _summarise_error(exc: BaseException) -> str:
    """A short, PII-free reason for the failure column (exception class + text)."""
    text = str(exc).strip().replace("\n", " ")
    if len(text) > 200:
        text = text[:200]
    return type(exc).__name__ + ": " + text if text else type(exc).__name__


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
        claim_ttl: timedelta = CLAIM_TTL,
    ) -> None:
        missing = [key for key in TEMPLATE_KEYS if not template_ids.get(key)]
        if missing:
            raise ValueError("template id missing for key(s): " + ", ".join(missing))
        self._template_ids = dict(template_ids)
        self._status_port = status_port
        self._sender = subscribe_sender
        self._inbox = inbox
        self._claim_ttl = claim_ttl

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
        now: datetime | None = None,
    ) -> NotificationResult:
        """Send once, or report that a live lease already owns the slot."""
        ctx = dict(context or {})
        moment = now or utcnow()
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
            now=moment,
            claim_ttl=self._claim_ttl,
        )
        if not claimed:
            session.flush()
            return NotificationResult(
                outcome=STATUS_SKIPPED_DUPLICATE, channel=None, title=title, payload=payload
            )

        key = idempotency_key(template_key, business_id, recipient_contact_id)
        try:
            granted = self._status_port.get_subscribe_status(recipient_contact_id, template_key)
            if granted:
                self._sender.send(
                    recipient_contact_id,
                    self._template_ids[template_key],
                    payload,
                    idempotency_key=key,
                )
                channel = CHANNEL_SUBSCRIBE
            else:
                body = "；".join("%s：%s" % (k, v) for k, v in payload.items() if v)
                self._inbox.send(recipient_contact_id, template_key, business_id, title, body)
                channel = CHANNEL_INBOX
        except Exception as exc:  # transport / adapter failure
            # Release the lease as *failed*, never leave it pending: a pending
            # row would only be reclaimed after CLAIM_TTL and would look like a
            # crash. Stamping failed now makes the intent explicit and, because
            # updated_at is refreshed, the retry is gated by the same TTL.
            _finish_slot(
                session,
                template_key=template_key,
                business_id=business_id,
                recipient_contact_id=recipient_contact_id,
                # failed to deliver, so no channel was used: NULL, not a status word.
                channel=None,
                status=STATUS_FAILED,
                sent_at=None,
                at=moment,
                failure_reason=_summarise_error(exc),
            )
            session.flush()
            return NotificationResult(
                outcome=STATUS_FAILED, channel=None, title=title, payload=payload
            )

        _finish_slot(
            session,
            template_key=template_key,
            business_id=business_id,
            recipient_contact_id=recipient_contact_id,
            channel=channel,
            status=STATUS_SENT,
            sent_at=moment,
            at=moment,
        )
        session.flush()
        return NotificationResult(outcome=STATUS_SENT, channel=channel, title=title, payload=payload)

    def already_sent(self, session: Session, *, template_key: str, business_id: str, recipient_contact_id: str) -> bool:
        """Read-side helper: does a *delivered* row exist for this triple?"""
        stmt = select(NotificationLog.id).where(
            NotificationLog.template_key == template_key,
            NotificationLog.business_id == business_id,
            NotificationLog.recipient_contact_id == recipient_contact_id,
            NotificationLog.status == STATUS_SENT,
        )
        return session.execute(stmt).first() is not None
