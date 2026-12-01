"""Regenerate every file under docs/checks from a real run.

Nothing in docs/checks is typed by hand: this script executes the migration cycle,
the test suite and the negative controls, then writes the machine-readable logs the
delivery正文 points at. Each log records the command, the working directory, the last
line of output and the exit code, so a reader can tell a green run from a copied
screenshot.

Usage (the database URL is required, never defaulted):

    python tools/run_checks.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKS = ROOT / "docs" / "checks"
PYTHON = sys.executable


def _run(args: list[str], *, label: str, env_extra: dict[str, str] | None = None) -> dict:
    """Run one command and return a machine-readable record."""
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if env_extra:
        env.update(env_extra)
    completed = subprocess.run(
        args,
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    # The last line is taken from stdout only: tools that write a warning to
    # stderr after the real summary must not displace the summary itself.
    out_lines = [line for line in stdout.splitlines() if line.strip()]
    err_lines = [line for line in stderr.splitlines() if line.strip()]
    last = out_lines[-1] if out_lines else (err_lines[-1] if err_lines else "")
    output = stdout + stderr
    return {
        "label": label,
        "command": " ".join(args),
        "cwd": str(ROOT),
        "exit_code": completed.returncode,
        "last_line": last,
        "output": output,
    }


CONSTRAINT_SQL = (
    "select conname || ' on ' || conrelid::regclass || ': ' || pg_get_constraintdef(oid) "
    "from pg_constraint where conname = 'uq_acad_notification_log_once'"
)


def _check_constraint(url: str) -> dict:
    """Read the unique key back from the catalogue the migration just wrote.

    The service inserts with ``ON CONFLICT ON CONSTRAINT``, so a missing or
    differently-ordered constraint would break idempotency while every unit test
    still passed against a schema that happened to have it. This step makes the
    constraint itself part of the recorded evidence.
    """
    from sqlalchemy import create_engine, text

    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            rows = [row[0] for row in conn.execute(text(CONSTRAINT_SQL))]
    finally:
        engine.dispose()
    return {
        "label": "unique constraint on acad_notification_log",
        "command": "sql: " + CONSTRAINT_SQL,
        "cwd": str(ROOT),
        "exit_code": 0 if rows else 1,
        "last_line": rows[0] if rows else "(constraint missing)",
        "output": chr(10).join(rows) if rows else "(constraint missing)",
    }

def _write_text(name: str, record: dict) -> None:
    body = [
        "label: " + record["label"],
        "command: " + record["command"],
        "cwd: " + record["cwd"],
        "exit_code: " + str(record["exit_code"]),
        "last_line: " + record["last_line"],
        "",
        "--- raw output ---",
        record["output"].rstrip(),
        "",
    ]
    (CHECKS / name).write_text("\n".join(body), encoding="utf-8")


def main() -> int:
    url = os.environ.get("ACAD_DATABASE_URL", "").strip() or os.environ.get("ACAD_TEST_DATABASE_URL", "").strip()
    if not url:
        print("set ACAD_DATABASE_URL (or ACAD_TEST_DATABASE_URL) before running", file=sys.stderr)
        return 2
    CHECKS.mkdir(parents=True, exist_ok=True)
    env = {"ACAD_DATABASE_URL": url, "ACAD_TEST_DATABASE_URL": url}
    summary: list[dict] = []

    # Reset to an empty schema first so the recorded "upgrade" really does create
    # every table instead of finding the database already at head.
    _run([PYTHON, "-m", "alembic", "downgrade", "base"], label="reset before evidence", env_extra=env)

    for label, args, name in (
        ("alembic upgrade head", [PYTHON, "-m", "alembic", "upgrade", "head"], "alembic-upgrade.log"),
        ("alembic downgrade base", [PYTHON, "-m", "alembic", "downgrade", "base"], "alembic-downgrade.log"),
        ("alembic upgrade head (again)", [PYTHON, "-m", "alembic", "upgrade", "head"], "alembic-reupgrade.log"),
    ):
        record = _run(args, label=label, env_extra=env)
        _write_text(name, record)
        summary.append({k: record[k] for k in ("label", "command", "exit_code", "last_line")})

    # The unique constraint is the idempotency mechanism itself, so it is read
    # back from pg_constraint rather than inferred from a green test run.
    constraint = _check_constraint(url)
    _write_text("constraint.log", constraint)
    summary.append({k: constraint[k] for k in ("label", "command", "exit_code", "last_line")})

    tests = _run([PYTHON, "-m", "pytest", "-v", "--no-header", "-p", "no:cacheprovider"], label="pytest -v", env_extra=env)
    _write_text("pytest.log", tests)
    summary.append({k: tests[k] for k in ("label", "command", "exit_code", "last_line")})

    passed = len(re.findall(r"PASSED", tests["output"]))
    summary.append({"label": "pytest passed count", "command": "grep PASSED docs/checks/pytest.log", "exit_code": 0, "last_line": str(passed)})

    demo = _run([PYTHON, "samples/demo_walkthrough.py"], label="demo walkthrough", env_extra=env)
    _write_text("demo-walkthrough.log", demo)
    summary.append({k: demo[k] for k in ("label", "command", "exit_code", "last_line")})

    controls = _run([PYTHON, "tools/negative_controls.py"], label="negative controls", env_extra=env)
    _write_text("negative-controls.log", controls)
    summary.append({k: controls[k] for k in ("label", "command", "exit_code", "last_line")})

    (CHECKS / "summary.json").write_text(
        json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "python": sys.version.split()[0],
                "commands": summary,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    for item in summary:
        print("%-34s exit=%s  %s" % (item["label"], item["exit_code"], item["last_line"]))
    bad = [item for item in summary if item["exit_code"] != 0]
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())