#!/usr/bin/env bash
set -euo pipefail
# Run from backend/. Each role belongs in a separately limited research service.
role="${MTF_PATTERNS_ROLE:?Set current, research, control or beat}"
: "${MTF_PATTERNS_BROKER_URL:?A separate research Redis is required}"
: "${DATABASE_URL:?A research database role is required}"
export OPENBLAS_NUM_THREADS="${MTF_PATTERNS_BLAS_THREADS:-1}"
export OMP_NUM_THREADS="${MTF_PATTERNS_BLAS_THREADS:-1}"
export MKL_NUM_THREADS="${MTF_PATTERNS_BLAS_THREADS:-1}"
if [[ "$role" == beat ]]; then
  exec celery -A app.mtf_patterns.worker:app beat --loglevel=INFO --schedule="${MTF_PATTERNS_BEAT_SCHEDULE:-/tmp/mtf-patterns-beat}"
fi
case "$role" in current|research|control) ;; *) echo 'Invalid MTF_PATTERNS_ROLE' >&2; exit 2;; esac
exec celery -A app.mtf_patterns.worker:app worker --loglevel=INFO --queues="mtf_patterns_${role}" \
  --concurrency="${MTF_PATTERNS_CONCURRENCY:-1}" --max-tasks-per-child="${MTF_PATTERNS_TASKS_PER_CHILD:-20}" \
  --max-memory-per-child="${MTF_PATTERNS_MEMORY_KB:-524288}" --hostname="patterns-${role}@%h"
