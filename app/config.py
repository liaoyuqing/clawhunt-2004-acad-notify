"""Runtime configuration.

Every WeChat subscribe-message template id is read from the environment.
Reading fails fast when a value is missing, and the raised message names the
variable only - it never echoes a value, so a secret can not leak through logs.
"""
from __future__ import annotations

import os
from typing import Mapping


class ConfigError(RuntimeError):
    """Raised when a required environment variable is missing or empty."""


#: Template keys used by the six trigger points. Order matters only for messages.
TEMPLATE_KEYS: tuple[str, ...] = (
    "enroll_success",
    "enroll_audit_result",
    "waitlist_promoted",
    "class_reminder_24h",
    "class_reminder_2h",
    "camp_apply_result",
    "review_invite",
)

ENV_PREFIX = "WX_TEMPLATE_"


def env_name_for(template_key: str) -> str:
    """Return the environment variable that carries *template_key*."""
    return ENV_PREFIX + template_key.upper()


def load_template_ids(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Collect all template ids or raise :class:`ConfigError`.

    The error lists the *names* only; values are never formatted into the
    message, and no default id is baked into the code.
    """
    env = os.environ if environ is None else environ
    ids: dict[str, str] = {}
    missing: list[str] = []
    for key in TEMPLATE_KEYS:
        name = env_name_for(key)
        raw = env.get(name)
        if raw is None or not raw.strip():
            missing.append(name)
            continue
        ids[key] = raw.strip()
    if missing:
        raise ConfigError(
            "missing required environment variable(s): " + ", ".join(missing)
        )
    return ids
