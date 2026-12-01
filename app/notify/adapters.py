"""Concrete adapters: the S5-GW inbox stub, the S3-MINI grant stub, and the
WeChat subscribe-message sender wrapper.

Both stubs write to real tables so that an assertion such as "the inbox got
exactly one row" is a database fact rather than a mock artefact. The subscribe
sender keeps a call log in memory and forwards to an injected transport, which
is what the tests count.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ..models import InboxNotification, SubscribeGrant


@dataclass
class InMemoryInbox:
    """Counting inbox used where a database row is not wanted (unit tests)."""

    calls: list[tuple[str, str, str, str, str]] = field(default_factory=list)

    def send(self, contact_id: str, template_key: str, business_id: str, title: str, body: str) -> None:
        self.calls.append((contact_id, template_key, business_id, title, body))


@dataclass
class CountingSender:
    """Subscribe sender that records every call and can be made to fail.

    Every call also records the ``idempotency_key`` it was handed, so a test can
    prove the same triple always yields the same key across a lease takeover.
    """

    calls: list[tuple[str, str, dict[str, str]]] = field(default_factory=list)
    idempotency_keys: list[str] = field(default_factory=list)
    fail_with: Exception | None = None

    def send(
        self,
        contact_id: str,
        template_id: str,
        payload: dict[str, str],
        *,
        idempotency_key: str,
    ) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.calls.append((contact_id, template_id, dict(payload)))
        self.idempotency_keys.append(idempotency_key)


class DbInboxChannel:
    """S5-GW stub: the in-app channel writes one row per notification."""

    def __init__(self, session: Session, *, org_id: str, site_id: str, created_by: str = "acad-notify") -> None:
        self._session = session
        self._org_id = org_id
        self._site_id = site_id
        self._created_by = created_by

    def send(self, contact_id: str, template_key: str, business_id: str, title: str, body: str) -> None:
        self._session.add(
            InboxNotification(
                org_id=self._org_id,
                site_id=self._site_id,
                created_by=self._created_by,
                recipient_contact_id=contact_id,
                template_key=template_key,
                business_id=business_id,
                title=title,
                body=body,
            )
        )
        self._session.flush()


class DbSubscribeStatusPort:
    """S3-MINI stub: the mini program records a grant row on 允许.

    No row, a revoked row, or a row written for a different template all mean
    "not authorised", so the caller only sends a subscribe message when this
    returns True.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_subscribe_status(self, contact_id: str, template_key: str) -> bool:
        stmt = select(SubscribeGrant).where(
            SubscribeGrant.contact_id == contact_id,
            SubscribeGrant.template_key == template_key,
            SubscribeGrant.deleted_at.is_(None),
        )
        grant = self._session.execute(stmt).scalar_one_or_none()
        if grant is None or not grant.granted:
            return False
        if grant.revoked_at is not None:
            return False
        return True


class StaticGrantPort:
    """Grant port backed by an explicit set - handy for unit-level tests."""

    def __init__(self, granted: set[tuple[str, str]] | None = None, allow_all: bool = False) -> None:
        self._granted = set(granted or set())
        self._allow_all = allow_all

    def get_subscribe_status(self, contact_id: str, template_key: str) -> bool:
        if self._allow_all:
            return True
        return (contact_id, template_key) in self._granted


class WeChatSubscribeSender:
    """Adapter around the WeChat ``subscribeMessage.send`` call.

    The transport is injected, so the tests replace it with a counter while the
    production wiring passes an HTTP client that talks to the mini-program
    gateway. The adapter only maps payload keys onto ``data`` entries and never
    logs the payload, which keeps personal data out of logs by construction.
    """

    def __init__(self, transport) -> None:
        self._transport = transport
        self.last_error: str | None = None

    def send(
        self,
        contact_id: str,
        template_id: str,
        payload: dict[str, str],
        *,
        idempotency_key: str,
    ) -> None:
        data = {key: {"value": value} for key, value in payload.items() if value}
        self._transport(contact_id=contact_id, template_id=template_id, data=data)


@dataclass
class SentSubscribeMessage:
    """Recorded transport payload, used by the sample script and the tests."""

    contact_id: str
    template_id: str
    data: dict[str, dict[str, str]]
    at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

