"""FastAPI surface.

The endpoints exist so the six triggers can be exercised over HTTP by the core
team's integration pass; the acceptance tests call the trigger functions
directly, which is the layer that matters. Both go through the same
:class:`NotificationService`, so an HTTP call and a scheduler tick can never
send the same notification twice.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, sessionmaker

from .db import make_engine, make_session_factory, normalise_url
from .notify.adapters import CountingSender, DbInboxChannel, DbSubscribeStatusPort, WeChatSubscribeSender
from .notify.ports import InboxChannel, SubscribeSender, SubscribeStatusPort
from .notify.service import NotificationService
from .notify.triggers import scan_due_reminders, scan_due_review_invites
from .settings import Settings


class ScanRequest(BaseModel):
    """A scheduler tick, sent by whatever cron the deployment uses."""

    now: datetime | None = Field(default=None, description="override the clock, UTC")


class NotificationView(BaseModel):
    outcome: str
    channel: str | None
    title: str


def create_app(
    *,
    settings: Settings,
    session_factory: sessionmaker[Session] | None = None,
    subscribe_sender: SubscribeSender | None = None,
    inbox_factory=None,
    status_port_factory=None,
) -> FastAPI:
    """Build the app.

    Every collaborator can be injected, which is how a deployment swaps the
    stubs for the real S3-MINI / S5-GW gateways without touching the triggers.
    """
    factory = session_factory or make_session_factory(make_engine(normalise_url(settings.database_url)))

    def get_session():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def build_service(session: Session) -> NotificationService:
        status_port = (
            status_port_factory(session) if status_port_factory else DbSubscribeStatusPort(session)
        )
        inbox = (
            inbox_factory(session)
            if inbox_factory
            else DbInboxChannel(session, org_id=settings.org_id, site_id=settings.site_id)
        )
        sender = subscribe_sender or CountingSender()
        return NotificationService(
            template_ids=settings.template_ids,
            status_port=status_port,
            subscribe_sender=sender,
            inbox=inbox,
        )

    app = FastAPI(title="Academy notifications", version="1.0.0")

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "templates": sorted(settings.template_ids)}

    @app.post("/internal/scans/reminders")
    def scan_reminders(payload: ScanRequest, session: Session = Depends(get_session)) -> dict[str, Any]:
        service = build_service(session)
        stats = scan_due_reminders(session, service, now=payload.now or datetime.now(timezone.utc))
        return {
            "considered": stats.considered,
            "sent": stats.sent,
            "duplicates": stats.duplicates,
            "per_template": stats.per_template,
        }

    @app.post("/internal/scans/review-invites")
    def scan_reviews(payload: ScanRequest, session: Session = Depends(get_session)) -> dict[str, Any]:
        service = build_service(session)
        stats = scan_due_review_invites(session, service, now=payload.now or datetime.now(timezone.utc))
        return {
            "considered": stats.considered,
            "sent": stats.sent,
            "duplicates": stats.duplicates,
            "per_template": stats.per_template,
        }

    return app
