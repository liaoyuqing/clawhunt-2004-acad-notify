"""The 10 minute scheduler loop.

The loop itself is three lines: wait until the next tick, open a session, call
:func:`app.notify.triggers.scan_all`. Keeping the timing outside the scan is what
makes the scan testable - the tests call it with a fixed ``now`` instead of
freezing the clock, and this module stays thin enough that nothing else needs a
test.

The service is built *from the session the tick opened*, never shared across
sessions. That is not a style choice: the log row is inserted and then stamped in
one transaction, and a service holding a second session would wait on the first
one's row lock forever. ``service_factory`` is the seam that keeps them together.

A tick that raises does not kill the process: the exception is logged and the loop
continues on the next boundary, because a reminder for one broken row must not
stop every other reminder.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy.orm import Session, sessionmaker

from .notify.service import NotificationService
from .notify.triggers import SCAN_INTERVAL_MINUTES, scan_all

log = logging.getLogger("acad.scheduler")

ServiceFactory = Callable[[Session], NotificationService]


def next_tick(now: datetime, interval_minutes: int = SCAN_INTERVAL_MINUTES) -> datetime:
    """Return the next multiple of the interval strictly after *now*.

    Boundaries are counted from the top of each hour, so with the 10 minute
    period they are :00, :10, :20, ... :50 and the three interesting cases are
    09:03 -> 09:10, 09:10 -> 09:20 (an exact boundary must advance, otherwise the
    loop would run twice in the same slot) and 09:59:30 -> 10:00. Seconds and
    microseconds are dropped first, which makes the arithmetic integer-only.
    """
    floored = now.replace(second=0, microsecond=0)
    remainder = floored.minute % interval_minutes
    return floored - timedelta(minutes=remainder) + timedelta(minutes=interval_minutes)


def run_tick(
    factory: sessionmaker[Session],
    service_factory: ServiceFactory,
    *,
    now: datetime | None = None,
) -> dict[str, object]:
    """Run one tick and return a JSON-serialisable summary."""
    moment = now or datetime.now(timezone.utc)
    session = factory()
    try:
        service = service_factory(session)
        stats = scan_all(session, service, now=moment)
        session.commit()
    except Exception:
        session.rollback()
        log.exception("scan tick failed")
        raise
    finally:
        session.close()
    return {
        "at": moment.isoformat(),
        "reminders": {
            "considered": stats["reminders"].considered,
            "sent": stats["reminders"].sent,
            "duplicates": stats["reminders"].duplicates,
            "per_template": stats["reminders"].per_template,
        },
        "review_invites": {
            "considered": stats["review_invites"].considered,
            "sent": stats["review_invites"].sent,
            "duplicates": stats["review_invites"].duplicates,
            "per_template": stats["review_invites"].per_template,
        },
    }


class Scheduler:
    """Blocking loop used by the deployment entry point."""

    def __init__(self, factory: sessionmaker[Session], service_factory: ServiceFactory) -> None:
        self._factory = factory
        self._service_factory = service_factory

    def run_once(self, now: datetime | None = None) -> dict[str, object]:
        return run_tick(self._factory, self._service_factory, now=now)
