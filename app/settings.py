"""Process settings assembled from the environment, with no secret echoes."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

from .config import load_template_ids


@dataclass(frozen=True)
class Settings:
    """Everything the app needs to boot; built once in :func:`from_env`."""

    database_url: str
    template_ids: dict[str, str]
    org_id: str
    site_id: str

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if environ is None else environ
        raw = env.get("ACAD_DATABASE_URL")
        if raw is None or not raw.strip():
            raise RuntimeError("missing required environment variable: ACAD_DATABASE_URL")
        return cls(
            database_url=raw.strip(),
            template_ids=load_template_ids(env),
            org_id=env.get("ACAD_ORG_ID", "org-academy-demo"),
            site_id=env.get("ACAD_SITE_ID", "site-shanghai-demo"),
        )
