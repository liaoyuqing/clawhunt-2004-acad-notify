"""Notification transport layer: ports, adapters, and the shared service."""

from .ports import InboxChannel, SubscribeSender, SubscribeStatusPort
from .service import NotificationResult, NotificationService, claim_slot

__all__ = [
    "InboxChannel",
    "SubscribeSender",
    "SubscribeStatusPort",
    "NotificationResult",
    "NotificationService",
    "claim_slot",
]
