"""``python -m app`` serves HTTP; ``python -m app --tick`` runs one scan pass."""
from __future__ import annotations

import argparse
import json
import os

import uvicorn

from .api import create_app
from .db import make_engine, make_session_factory
from .factory import default_wiring, service_factory_for
from .scheduler import run_tick
from .settings import Settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app")
    parser.add_argument("--tick", action="store_true", help="run one scheduler pass and exit")
    parser.add_argument("--host", default=os.environ.get("ACAD_HOST") or None)
    parser.add_argument("--port", type=int, default=int(os.environ.get("ACAD_PORT", "8051")))
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    factory = make_session_factory(make_engine(settings.database_url))
    wiring = default_wiring(settings, factory)
    if args.tick:
        summary = run_tick(factory, service_factory_for(wiring), now=None)
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    if not args.host:
        # No default bind address: the deployment decides where the process listens.
        parser.error("pass --host (or set ACAD_HOST) when serving HTTP")
    uvicorn.run(create_app(settings=settings, session_factory=factory), host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())