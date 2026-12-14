#!/bin/sh
set -e
case "${SERVICE_ROLE:-web}" in
  web)
    exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips='*' ;;
  worker)
    exec celery -A app.worker worker --loglevel=INFO --concurrency="${WORKER_CONCURRENCY:-2}" ;;
  beat)
    exec celery -A app.worker beat --loglevel=INFO --schedule=/tmp/celerybeat-schedule ;;
  *)
    echo "unknown SERVICE_ROLE=$SERVICE_ROLE (use web|worker|beat)" >&2; exit 1 ;;
esac
