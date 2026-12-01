"""Message renderers for the seven template keys.

Every renderer returns ``(title, payload)``; the payload is a flat mapping of
short strings that the subscribe adapter maps onto WeChat data fields. Two
rules are enforced here rather than left to callers:

* a rejected camp application never carries the internal reason - the branch is
  explicit, and the context key is simply not read;
* nothing personal (mobile, e-mail, id card) is ever put into a payload, which
  :func:`app.pii.assert_no_pii` re-checks after rendering.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from .config import TEMPLATE_KEYS


def _fmt(moment: datetime | None) -> str:
    """Render a timestamp for a message body; timezone aware values are kept."""
    if moment is None:
        return ""
    return moment.strftime("%Y-%m-%d %H:%M")


class UnknownTemplateError(KeyError):
    """Raised for a template key that has no renderer."""


def _enroll_success(ctx: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """Trigger 1: registration succeeded, waitlisted, or queued for audit."""
    outcome = ctx.get("outcome", "enrolled")
    labels = {
        "enrolled": "报名成功",
        "waitlisted": "已进入候补",
        "pending_audit": "已提交，等待审核",
    }
    label = labels.get(outcome, "报名已登记")
    title = label
    payload = {
        "title": title,
        "session_title": ctx.get("session_title", ""),
        "starts_at": _fmt(ctx.get("starts_at")),
        "outcome": outcome,
        "remark": ctx.get("remark", "请按时到场，如需取消请在小程序内操作"),
    }
    if outcome == "waitlisted":
        payload["waitlist_no"] = str(ctx.get("waitlist_no", ""))
    return title, payload


def _enroll_audit_result(ctx: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """Trigger 2: registration audit passed or was rejected."""
    passed = ctx.get("audit_passed") is True
    title = "报名审核通过" if passed else "报名审核未通过"
    payload = {
        "title": title,
        "session_title": ctx.get("session_title", ""),
        "starts_at": _fmt(ctx.get("starts_at")),
        "audit_result": "passed" if passed else "rejected",
        "remark": ctx.get("remark", ""),
    }
    return title, payload


def _waitlist_promoted(ctx: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """Trigger 3: a waitlisted seat became a confirmed seat."""
    title = "候补转正成功"
    payload = {
        "title": title,
        "session_title": ctx.get("session_title", ""),
        "starts_at": _fmt(ctx.get("starts_at")),
        "remark": ctx.get("remark", "名额已确认，请按时到场"),
    }
    return title, payload


def _reminder(ctx: dict[str, Any], hours: int) -> tuple[str, dict[str, str]]:
    """Trigger 4: the 24 hour and 2 hour pre-class reminders."""
    title = "开课前 %d 小时提醒" % hours
    payload = {
        "title": title,
        "session_title": ctx.get("session_title", ""),
        "starts_at": _fmt(ctx.get("starts_at")),
        "lead_time": "T-%dh" % hours,
    }
    return title, payload


def _camp_apply_result(ctx: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """Trigger 5: interview / admitted / rejected.

    The rejected branch deliberately builds a payload without any reason field;
    ``internal_reject_reason`` in the context is never read, so an internal note
    can not reach the candidate even when the caller passes it in.
    """
    stage = ctx.get("stage", "")
    title_by_stage = {
        "interview": "训练营申请进入面试",
        "admitted": "训练营申请已录取",
        "rejected": "训练营申请未录取",
    }
    if stage not in title_by_stage:
        raise UnknownTemplateError("camp stage: " + str(stage))
    title = title_by_stage[stage]
    payload = {
        "title": title,
        "camp_name": ctx.get("camp_name", ""),
        "stage": stage,
    }
    if stage == "interview":
        payload["interview_at"] = _fmt(ctx.get("interview_at"))
        payload["remark"] = "请按约定时间参加面试"
    elif stage == "admitted":
        payload["remark"] = "录取通知详见站内通知"
    else:
        # Rejected: no reason, no reviewer, no score - only the outcome.
        payload["remark"] = "感谢参与，可继续关注后续批次"
    return title, payload


def _review_invite(ctx: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """Trigger 6: review invitation for a completed seat."""
    title = "邀请评价本次课程"
    payload = {
        "title": title,
        "session_title": ctx.get("session_title", ""),
        "ended_at": _fmt(ctx.get("ends_at")),
        "remark": ctx.get("remark", "评价入口在小程序课程详情页"),
    }
    return title, payload


RENDERERS = {
    "enroll_success": _enroll_success,
    "enroll_audit_result": _enroll_audit_result,
    "waitlist_promoted": _waitlist_promoted,
    "class_reminder_24h": lambda ctx: _reminder(ctx, 24),
    "class_reminder_2h": lambda ctx: _reminder(ctx, 2),
    "camp_apply_result": _camp_apply_result,
    "review_invite": _review_invite,
}

assert set(RENDERERS) == set(TEMPLATE_KEYS), "renderer set must cover every template key"


def render(template_key: str, ctx: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """Render *template_key*; raises :class:`UnknownTemplateError` when missing."""
    renderer = RENDERERS.get(template_key)
    if renderer is None:
        raise UnknownTemplateError("template key: " + str(template_key))
    return renderer(ctx)
