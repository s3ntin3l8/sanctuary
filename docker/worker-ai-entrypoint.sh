#!/bin/sh
# Entrypoint for the `ai` Celery worker (+ embedded beat).
#
# Resolves --concurrency from the DB (the single source of truth, set via the
# Settings UI: the chat host's request limit plus 2 processes, see
# app/services/worker_control.py) so a UI change survives container restarts,
# and writes every host's request limit to Redis (app/cli/worker_pools.py) so
# the limit keys exist from the first request, even after a Redis restart.
# Falls back to 4 (default limit 2 + 2) when the DB isn't readable yet (e.g.
# first boot before migrations); the request-slot script falls back to the
# default limit when a key is absent. Live changes from the UI are applied via
# Celery remote control; this only sets the boot value.
set -eu

CONCURRENCY="$(python -m app.cli.worker_pools ai 2>/dev/null || echo 4)"
echo "worker-ai: starting with --concurrency=${CONCURRENCY}"

exec python -m celery -A app.tasks.celery_app worker -B \
    -n ai@%h --loglevel=INFO -Q interactive,ai \
    --concurrency="${CONCURRENCY}" \
    --max-tasks-per-child=50 \
    --without-gossip --without-mingle --without-heartbeat
