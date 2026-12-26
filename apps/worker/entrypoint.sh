#!/bin/sh
set -e

# An environment value wins; otherwise the key the `init-secrets` service generated (shared with the API only;
# the worker never receives AUTH_SECRET).
if [ -z "$JOB_SECRET_KEY" ] && [ -r /run/clevis/job/job_secret ]; then
  JOB_SECRET_KEY=$(cat /run/clevis/job/job_secret)
  export JOB_SECRET_KEY
fi

if [ -z "$DB_NAME" ] || [ -z "$JOB_SECRET_KEY" ] || [ -z "$REDIS_PASSWORD" ]; then
  echo "ERROR: DB_NAME, JOB_SECRET_KEY, and REDIS_PASSWORD must be set" >&2
  exit 1
fi

# Percent-encodes so URI delimiters in the value (@, :, /, %, #, ...) aren't
# misparsed as part of the connection URL's structure.
_urlenc() {
  python -c 'import sys, urllib.parse; sys.stdout.write(urllib.parse.quote(sys.argv[1], safe=""))' "$1"
}

_db_name_enc=$(_urlenc "$DB_NAME")

# Built here rather than a directly-set REDIS_URL so the raw password only needs
# setting once (same as apps/api/entrypoint.sh's REDIS_URL export).
export REDIS_URL="redis://:$(_urlenc "$REDIS_PASSWORD")@redis:6379/0"

# The worker's own restricted database role, created by the API at startup (src/cli/provision_db_roles.py); the
# compose file passes it no other database credential. DB_USER/DB_PASSWORD are for setups outside compose.
if [ -z "$WORKER_DB_PASSWORD" ] && [ -r /run/clevis/job/worker_db_password ]; then
  WORKER_DB_PASSWORD=$(cat /run/clevis/job/worker_db_password)
fi
if [ -n "$WORKER_DB_PASSWORD" ]; then
  export DATABASE_URL="postgresql+psycopg://clevis_worker:$(_urlenc "$WORKER_DB_PASSWORD")@db:5432/${_db_name_enc}"
elif [ -n "$DB_USER" ] && [ -n "$DB_PASSWORD" ]; then
  export DATABASE_URL="postgresql+psycopg://$(_urlenc "$DB_USER"):$(_urlenc "$DB_PASSWORD")@db:5432/${_db_name_enc}"
else
  echo "ERROR: either WORKER_DB_PASSWORD or (DB_USER and DB_PASSWORD) must be set" >&2
  exit 1
fi

unset DB_USER DB_PASSWORD WORKER_DB_PASSWORD
exec python src/worker.py
