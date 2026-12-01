"""Ports the service depends on.

Both channels hang off one service object so that a trigger never talks to a
transport directly: the in-app channel is the S5-GW stub and the subscribe
message channel is the WeChat adapter. Swapping either for the real gateway is
a constructor change in :mod:`app.api`, nothing else.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class SubscribeStatusPort(Protocol):
    """S3-MINI: has the member authorised this template?"""

    def get_subscribe_status(self, contact_id: str, template_key: str) -> bool:
        """Return True only when the member authorised *template_key*."""


@runtime_checkable
class SubscribeSender(Protocol):
    """WeChat subscribe message sender (``subscribeMessage.send``)."""

    def send(
        self,
        contact_id: str,
        template_id: str,
        payload: dict[str, str],
        *,
        idempotency_key: str,
    ) -> None:
        """Deliver one subscribe message; raises on transport failure.

        ``idempotency_key`` is a hash of (template_key, business_id, recipient) so
        a gateway that saw a replayed delivery (a reclaimed lease whose first
        attempt *did* reach the wire before the worker died) can drop it.
        """


@runtime_checkable
class InboxChannel(Protocol):
    """S5-GW: the in-app (站内) notification channel."""

    def send(self, contact_id: str, template_key: str, business_id: str, title: str, body: str) -> None:
        """Write one in-app notification for *contact_id*."""
