#!/bin/sh
# Entrypoint for the `ingest` Celery worker.
#
# Resolves --concurrency from the DB (the single source of truth, set via the
# Settings UI: the OCR host's request limit + 2, see
# app/services/worker_control.py) so a UI change survives container restarts,
# and writes every host's request limit to Redis (app/cli/worker_pools.py) so
# the per-request limit has live keys from the first extraction, even across a
# Redis restart. Falls back to 4 (the default limit + 2) when the DB isn't
# readable yet (e.g. first boot before migrations); the request-slot script
# falls back to the same default if a limit key is absent. Live changes from
# the UI are applied via Celery remote control (worker pool) and a direct
# Redis SET (limit key); this only sets the boot value.
set -eu

CONCURRENCY="$(python -m app.cli.worker_pools ingest 2>/dev/null || echo 4)"
echo "worker-ingest: starting with --concurrency=${CONCURRENCY}"

exec python -m celery -A app.tasks.celery_app worker \
    -n ingest@%h --loglevel=INFO -Q interactive,remote,ingest \
    --concurrency="${CONCURRENCY}" \
    --max-tasks-per-child=20 \
    --without-gossip --without-mingle --without-heartbeat
