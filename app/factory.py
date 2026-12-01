"""Wiring: one place that decides which adapter answers which port.

The triggers never import an adapter. Everything is assembled here, so moving
from the S3-MINI / S5-GW stubs to the real gateways is a change to this file plus
two constructor arguments, and no trigger or test has to move.

``service_factory_for`` returns a callable that binds a *fresh* service to the
session it is given. The scheduler relies on that: the idempotency row must be
inserted and stamped inside one transaction, so the service may never hold a
second session.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from sqlalchemy.orm import Session, sessionmaker

from .notify.adapters import CountingSender, DbInboxChannel, DbSubscribeStatusPort
from .notify.ports import InboxChannel, SubscribeSender, SubscribeStatusPort
from .notify.service import NotificationService
from .settings import Settings


@dataclass
class Wiring:
    """Per-process adapters; ``subscribe_sender`` is the only stateful one."""

    settings: Settings
    session_factory: sessionmaker[Session]
    subscribe_sender: SubscribeSender

    def service_for(self, session: Session) -> NotificationService:
        """Build a service bound to *session* (both stubs read and write it)."""
        status_port: SubscribeStatusPort = DbSubscribeStatusPort(session)
        inbox: InboxChannel = DbInboxChannel(
            session, org_id=self.settings.org_id, site_id=self.settings.site_id
        )
        return NotificationService(
            template_ids=self.settings.template_ids,
            status_port=status_port,
            subscribe_sender=self.subscribe_sender,
            inbox=inbox,
        )


def default_wiring(settings: Settings, session_factory: sessionmaker[Session]) -> Wiring:
    """Production wiring: grants and inbox from PostgreSQL, sender injectable."""
    return Wiring(
        settings=settings,
        session_factory=session_factory,
        subscribe_sender=CountingSender(),
    )


def service_factory_for(wiring: Wiring) -> Callable[[Session], NotificationService]:
    """Adapt :meth:`Wiring.service_for` to the scheduler's expected callable."""
    return wiring.service_for
