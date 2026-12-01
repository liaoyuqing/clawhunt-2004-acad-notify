"""Configuration and personal-data guard, without a database.

These are the two failure modes a reviewer can not see in a green end-to-end run:
a template id hard-coded into the code, and a message that quietly carries a
mobile number. Both are asserted directly.
"""
from __future__ import annotations

import pytest

from app.config import TEMPLATE_KEYS, ConfigError, env_name_for, load_template_ids
from app.pii import PiiLeakError, assert_no_pii, find_pii
from app.templates import UnknownTemplateError, render


def _full_env() -> dict[str, str]:
    return {env_name_for(key): "tpl-" + key for key in TEMPLATE_KEYS}


def test_every_template_id_comes_from_the_environment():
    env = _full_env()
    ids = load_template_ids(env)
    assert set(ids) == set(TEMPLATE_KEYS)
    assert ids["class_reminder_24h"] == "tpl-class_reminder_24h"


def test_missing_template_id_fails_fast_and_names_only_the_variable():
    env = _full_env()
    del env["WX_TEMPLATE_REVIEW_INVITE"]
    with pytest.raises(ConfigError) as excinfo:
        load_template_ids(env)
    message = str(excinfo.value)
    assert "WX_TEMPLATE_REVIEW_INVITE" in message
    assert "tpl-" not in message


def test_blank_template_id_counts_as_missing():
    env = _full_env()
    env["WX_TEMPLATE_CAMP_APPLY_RESULT"] = "   "
    with pytest.raises(ConfigError):
        load_template_ids(env)


def test_pii_guard_accepts_a_clean_payload():
    payload = {"title": "开课前 24 小时提醒", "session_title": "示例课·会员增长闭门会", "lead_time": "T-24h"}
    assert find_pii(payload) == []
    assert_no_pii(payload)


@pytest.mark.parametrize(
    "value, category",
    [
        ("请联系 13800001234 确认", "mobile_number"),
        ("回电 02164001234 即可", "landline_number"),
        ("邮箱 demo.member@example.com", "email_address"),
        ("证件 310101199001010011", "id_card_number"),
    ],
)
def test_pii_guard_rejects_personal_data_in_a_value(value: str, category: str):
    with pytest.raises(PiiLeakError) as excinfo:
        assert_no_pii({"remark": value})
    message = str(excinfo.value)
    assert category in message
    # The exception names the category and the path, never the value itself.
    assert value not in message


def test_pii_guard_rejects_a_forbidden_field_name():
    with pytest.raises(PiiLeakError) as excinfo:
        assert_no_pii({"member_phone": "000"})
    assert "forbidden_field" in str(excinfo.value)


def test_pii_guard_walks_nested_structures():
    """A number buried two levels down is still found, and the path is reported."""
    payload = {"data": {"items": [{"note": "回电 13900002222"}]}}
    with pytest.raises(PiiLeakError) as excinfo:
        assert_no_pii(payload)
    assert "data.items[0].note:mobile_number" in str(excinfo.value)


def test_every_renderer_output_passes_the_guard():
    """Rendering all seven templates with plain context never trips the guard."""
    contexts = {
        "enroll_success": {"outcome": "enrolled", "session_title": "示例课"},
        "enroll_audit_result": {"audit_passed": True, "session_title": "示例课"},
        "waitlist_promoted": {"session_title": "示例课"},
        "class_reminder_24h": {"session_title": "示例课"},
        "class_reminder_2h": {"session_title": "示例课"},
        "camp_apply_result": {"stage": "rejected", "camp_name": "示例训练营"},
        "review_invite": {"session_title": "示例课"},
    }
    for key in TEMPLATE_KEYS:
        title, payload = render(key, contexts[key])
        assert title
        assert_no_pii(payload)


def test_unknown_template_key_is_rejected():
    with pytest.raises(UnknownTemplateError):
        render("no_such_template", {})


def test_rejected_camp_application_carries_no_internal_reason():
    """The order says a rejected application must not show the internal reason.

    The renderer is handed the internal note on purpose; it must not appear
    anywhere in the payload, and no key may invite one.
    """
    ctx = {
        "stage": "rejected",
        "camp_name": "示例训练营·第二期",
        "internal_reject_reason": "内部备注：行业不符，推荐人评分偏低",
    }
    title, payload = render("camp_apply_result", ctx)
    assert title == "训练营申请未录取"
    assert "internal" not in " ".join(payload)
    joined = " ".join(str(value) for value in payload.values())
    assert "内部备注" not in joined
    assert "推荐人评分" not in joined
    assert payload["remark"] == "感谢参与，可继续关注后续批次"


def test_camp_stages_map_to_distinct_titles():
    titles = {
        stage: render("camp_apply_result", {"stage": stage, "camp_name": "示例训练营"})[0]
        for stage in ("interview", "admitted", "rejected")
    }
    assert titles == {
        "interview": "训练营申请进入面试",
        "admitted": "训练营申请已录取",
        "rejected": "训练营申请未录取",
    }


def test_a_remark_that_smuggles_a_number_is_refused_before_sending():
    """Even a remark that sneaks a number in is refused before it is sent."""
    with pytest.raises(PiiLeakError):
        rendered = render("review_invite", {"session_title": "示例课", "remark": "联系人 13800001234"})
        assert_no_pii(rendered[1])
