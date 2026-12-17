"""Print one Celery worker's process count, and publish the host limits to Redis.

Run by the worker entrypoints (docker/worker-*-entrypoint.sh) and the Makefile
at worker start to resolve ``--concurrency`` from the database, the single
source of truth (Settings → AI → Hosts). It also writes the request limits of
every host to Redis, so the limit keys exist from the first request even
after a Redis restart. Exits non-zero when the database cannot be read yet
(e.g. before migrations); the caller falls back to a default.

    python -m app.cli.worker_pools ai|ingest
"""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> None:
    from app.config import SessionLocal
    from app.services.ai_config import publish_host_limits
    from app.services.worker_control import pool_sizes

    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in ("ai", "ingest"):
        raise SystemExit("usage: python -m app.cli.worker_pools ai|ingest")

    db = SessionLocal()
    try:
        size = pool_sizes(db)[args[0]]
        publish_host_limits(db)
    finally:
        db.close()
    print(size)


if __name__ == "__main__":
    main()
