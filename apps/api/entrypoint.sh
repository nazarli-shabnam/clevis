#!/bin/sh
set -e

# JOB_SECRET_KEY and AUTH_SECRET: an environment value always wins (multi-replica / multi-host deployments
# must share one value this way). When unset, use the one the `init-secrets` service generated on its first run
# and keeps on a named volume (see docker-compose.yml); the check below then fails only if neither exists.
if [ -z "$JOB_SECRET_KEY" ] && [ -r /run/clevis/job/job_secret ]; then
  JOB_SECRET_KEY=$(cat /run/clevis/job/job_secret)
  export JOB_SECRET_KEY
fi
if [ -z "$AUTH_SECRET" ] && [ -r /run/clevis/auth/auth_secret ]; then
  AUTH_SECRET=$(cat /run/clevis/auth/auth_secret)
  export AUTH_SECRET
fi

# Passwords of the restricted database roles: the environment wins, else what init-secrets generated.
if [ -z "$API_DB_PASSWORD" ] && [ -r /run/clevis/auth/api_db_password ]; then
  API_DB_PASSWORD=$(cat /run/clevis/auth/api_db_password)
fi
if [ -z "$WORKER_DB_PASSWORD" ] && [ -r /run/clevis/job/worker_db_password ]; then
  WORKER_DB_PASSWORD=$(cat /run/clevis/job/worker_db_password)
fi

if [ -z "$DB_USER" ] || [ -z "$DB_NAME" ] || [ -z "$DB_PASSWORD" ] || [ -z "$JOB_SECRET_KEY" ] || [ -z "$AUTH_SECRET" ] || [ -z "$REDIS_PASSWORD" ]; then
  echo "ERROR: DB_USER, DB_NAME, DB_PASSWORD, REDIS_PASSWORD, JOB_SECRET_KEY and AUTH_SECRET must all be set (the last two may come from the init-secrets volume)" >&2
  exit 1
fi

# Keep in step with AUTH_SECRET_MIN_LENGTH in src/core/config.py.
if [ "${#AUTH_SECRET}" -lt 32 ]; then
  echo "ERROR: AUTH_SECRET must be at least 32 characters (generate one with: openssl rand -hex 32)" >&2
  exit 1
fi

# Percent-encodes so URI delimiters in the value (@, :, /, %, #, ...) aren't
# misparsed as part of the connection URL's structure.
_urlenc() {
  python -c 'import sys, urllib.parse; sys.stdout.write(urllib.parse.quote(sys.argv[1], safe=""))' "$1"
}

_db_user_enc=$(_urlenc "$DB_USER")
_db_password_enc=$(_urlenc "$DB_PASSWORD")
_db_name_enc=$(_urlenc "$DB_NAME")
_redis_password_enc=$(_urlenc "$REDIS_PASSWORD")

# Built here so the raw password is set once. Must be set before `alembic upgrade
# head` below, since alembic/env.py imports src.core.config, which requires REDIS_URL.
export REDIS_URL="redis://:${_redis_password_enc}@redis:6379/0"

# Migrations run under the DB_USER superuser credential -- it owns the tables (table
# owners bypass RLS unless FORCE is set, see migration 0030) and needs DDL/GRANT
# privilege the runtime clevis_api role intentionally lacks.
export DATABASE_URL="postgresql+psycopg://${_db_user_enc}:${_db_password_enc}@db:5432/${_db_name_enc}"
export AUTH_SECRET
python -m alembic upgrade head

# Create or converge the clevis_api / clevis_worker roles and their grants (needs the owner credential).
API_DB_PASSWORD="$API_DB_PASSWORD" WORKER_DB_PASSWORD="$WORKER_DB_PASSWORD" python -m src.cli.provision_db_roles

# The running app connects as clevis_api so Row-Level Security applies (DB_USER is a superuser and bypasses it),
# and the owner's password does not stay in the server process. Without a role password (no init-secrets volume
# and none set) it keeps the shared credential.
if [ -n "$API_DB_PASSWORD" ]; then
  export DATABASE_URL="postgresql+psycopg://clevis_api:$(_urlenc "$API_DB_PASSWORD")@db:5432/${_db_name_enc}"
  unset DB_USER DB_PASSWORD
fi
unset API_DB_PASSWORD WORKER_DB_PASSWORD _db_password_enc

# Trust X-Forwarded-Proto from Traefik so request.url_for() (GitHub OAuth
# redirect_uri) reports https instead of the http uvicorn receives behind the proxy --
# otherwise GitHub rejects the callback. The default trusts loopback and the private ranges Docker allocates
# its networks from (so a proxy on the compose network is trusted), not every peer; set FORWARDED_ALLOW_IPS
# (comma-separated IPs/CIDRs, e.g. the proxy's address) to narrow it further, or to '*' to trust any peer. It
# matters because the per-IP rate limits and the IPs recorded in audit and session rows come from X-Forwarded-For.
_default_forwarded_allow_ips="127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"
exec uvicorn src.main:app --host 0.0.0.0 --port 8080 --proxy-headers --forwarded-allow-ips="${FORWARDED_ALLOW_IPS:-$_default_forwarded_allow_ips}"
