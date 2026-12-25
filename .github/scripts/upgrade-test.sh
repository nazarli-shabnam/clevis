#!/bin/sh
# Upgrade test: start the base commit's stack, put data in it, then start this checkout on the same volumes, as a
# redeploy does. .env is the one written for the base commit, so a newly required variable fails here too.
# Uses its own compose project, whose volumes it destroys on exit. Usage: upgrade-test.sh <base-commit>
set -eu
export COMPOSE_PROJECT_NAME=clevis-upgrade-test
if [ -e .env ]; then
  echo "ERROR: .env already exists here; run this from a clean checkout" >&2
  exit 1
fi
head_dir=$(pwd)
work=$(mktemp -d)
base_dir=$work/base
git worktree add -q --detach "$base_dir" "$1"

made_env=
cleanup() {
  status=$?
  cd "$head_dir"
  [ "$status" -eq 0 ] || docker compose logs --tail 100 || true
  docker compose down -v || true
  git worktree remove --force "$base_dir" || true
  [ -z "$made_env" ] || rm -f .env
  rm -rf "$work"
}
trap cleanup EXIT

sed -e 's|^DB_USER=.*|DB_USER=clevis|' -e 's|^DB_PASSWORD=.*|DB_PASSWORD=clevis|' \
    -e 's|^DB_NAME=.*|DB_NAME=clevis|' \
    -e 's|^REDIS_PASSWORD=.*|REDIS_PASSWORD=ci-upgrade-redis-password-not-for-production|' \
    "$base_dir/.env.example" > "$base_dir/.env"

post() {  # post <path> <json>: fails on any non-2xx answer
  docker compose exec -T api python -c 'import sys, urllib.request as u
u.urlopen(u.Request("http://localhost:8080" + sys.argv[1], sys.argv[2].encode(), {"Content-Type": "application/json"}))' "$1" "$2"
}
sql() {
  docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -1 -q -At -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
}
counts() {
  echo "SELECT (SELECT count(*) FROM users), (SELECT count(*) FROM orgs), (SELECT count(*) FROM memberships),
        (SELECT count(*) FROM scan_results), (SELECT count(*) FROM jobs);" | sql
}
account='{"email": "upgrade@example.com", "password": "upgrade-test-password-1"}'

echo "== start the base version"
cd "$base_dir"
docker compose up --build -d --wait api worker
post /auth/setup "$account"
sql <<'SQL'
INSERT INTO orgs (github_login, badge_enabled) VALUES ('upgrade-org', true);
INSERT INTO tenants (kind, org_id) SELECT 'org', id FROM orgs;
UPDATE orgs SET tenant_id = tenants.id FROM tenants WHERE tenants.org_id = orgs.id;
INSERT INTO memberships (tenant_id, user_id, role) SELECT o.tenant_id, u.id, 'admin' FROM orgs o, users u;
INSERT INTO scan_results (owner, score, total_checks, failed_checks, checks_json, tenant_id)
  SELECT github_login, 80, 5, 1, '[]', tenant_id FROM orgs;
INSERT INTO jobs (job_type, payload, status, tenant_id) SELECT 'actions.cache.clear', '{}', 'done', tenant_id FROM orgs;
SQL
before=$(counts)

echo "== upgrade to this checkout"
cd "$head_dir"
made_env=1
cp "$base_dir/.env" .env
docker compose up --build -d --wait api worker
post /auth/login "$account"
after=$(counts)
if [ "$before" != "$after" ]; then
  echo "ERROR: row counts changed across the upgrade: $before -> $after" >&2
  exit 1
fi
# Ask the database itself: the API only logs a missing grant, from a background task that may not have run yet.
ungranted=$(echo "SELECT relname FROM pg_class c WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p')
      AND relname <> 'alembic_version' AND NOT has_table_privilege('clevis_api', c.oid, 'SELECT');" | sql)
if [ -n "$ungranted" ]; then
  echo "ERROR: clevis_api cannot read after the upgrade: $ungranted" >&2
  exit 1
fi
echo "upgrade ok ($after rows kept)"
