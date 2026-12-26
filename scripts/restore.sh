#!/usr/bin/env sh
# Restores an archive written by scripts/backup.sh onto a fresh Compose stack: both secret volumes first (so
# init-secrets finds them instead of generating new ones), then the database.
#
#   sh scripts/restore.sh <archive.tgz> [--force]     # set COMPOSE_FILE for override files
#
# Use it on a host where the stack has not run yet (or after `docker compose down -v`), with the same .env as the
# backup. It refuses to overwrite: if a secret volume already holds a different secret or the database already has
# tables it stops, unless --force. It starts only the db service; start the rest afterwards with `docker compose up -d`.
set -eu
cd "$(dirname "$0")/.."

archive=${1:-}
force=${2:-}
[ -n "$archive" ] && [ -f "$archive" ] || { echo "usage: sh scripts/restore.sh <archive.tgz> [--force]" >&2; exit 2; }
[ -z "$force" ] || [ "$force" = "--force" ] || { echo "restore: unknown option $force" >&2; exit 2; }
HELPER_IMAGE=${BACKUP_HELPER_IMAGE:-busybox:1.38}
# $archive may be relative: make it absolute before the working directory changes below.
case "$archive" in /*) ;; *) archive="$PWD/$archive" ;; esac

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT INT TERM
umask 077
tar xzf "$archive" -C "$work"
for f in MANIFEST.txt clevis.sql job-secret.tar auth-secret.tar; do
  [ -s "$work/$f" ] || { echo "restore: $archive is not a clevis backup (missing $f)" >&2; exit 1; }
done

project=$(docker compose config | sed -n 's/^name: *//p' | head -n 1)
[ -n "$project" ] || { echo "restore: could not read the Compose project name" >&2; exit 1; }

# Creates the stack's volumes with Compose's labels (so Compose adopts them), without starting anything.
docker compose up --no-start init-secrets >/dev/null
for v in job-secret auth-secret;
  name="${project}_$v"
  if ! has_files=$(docker run --rm -v "$name:/v:ro" "$HELPER_IMAGE" sh -c '[ -n "$(ls -A /v 2>/dev/null)" ] && echo true || echo false'); then
    echo "restore: failed to check volume $name" >&2
    exit 1
  fi
  if [ "$has_files" = "true" ]; then
    if [ "$force" != "--force" ]; then
      match=true
      if ! file_list=$(docker run --rm -v "$name:/v:ro" "$HELPER_IMAGE" sh -c 'cd /v && find . -maxdepth 1 ! -name .'); then
        echo "restore: failed to enumerate files in volume $name" >&2
        exit 1
      fi
      while IFS= read -r f_path; do
        [ -n "$f_path" ] || continue
        fname="$(basename "$f_path")"
        [ "$fname" = "." ] && continue
        if ! existing_file=$(docker run --rm -v "$name:/v:ro" "$HELPER_IMAGE" cat "/v/$fname" 2>/dev/null || docker run --rm -v "$name:/v:ro" "$HELPER_IMAGE" readlink "/v/$fname"); then
          echo "restore: failed to read existing secret file or symlink $fname in volume $name" >&2
          exit 1
        fi
        incoming_file=$(tar xOf "$work/$v.tar" "./$fname" 2>/dev/null || tar xOf "$work/$v.tar" "$fname" 2>/dev/null || true)
        if [ "$existing_file" != "$incoming_file" ]; then
          match=false
          break
        fi
      done <<EOF
$file_list
EOF
      if [ "$match" = "false" ]; then
        echo "restore: volume $name already holds a different secret; refusing to replace it (use --force to overwrite)" >&2
        exit 1
      fi
    fi
  fi
done
for v in job-secret auth-secret; do
  docker run --rm -i -v "${project}_$v:/v" "$HELPER_IMAGE" sh -c 'rm -rf /v/* /v/.[!.]* 2>/dev/null; tar xf - -C /v' < "$work/$v.tar"
done
echo "restore: secret volumes restored"

docker compose up -d db
# The image runs a temporary server (unix socket only) while it initializes a new volume, and the healthcheck can
# pass against it; the real server is the one that accepts TCP connections.
i=0
until docker compose exec -T db sh -c 'pg_isready -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' >/dev/null 2>&1; do
  i=$((i + 1))
  [ "$i" -le 60 ] || { echo "restore: the database did not become ready" >&2; exit 1; }
  sleep 2
done

tables=$(echo "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'" | docker compose exec -T db sh -c 'psql -At -U "$POSTGRES_USER" "$POSTGRES_DB"')
if [ "${tables:-0}" != "0" ] && [ "$force" != "--force" ]; then
  echo "restore: the database already has $tables tables; refusing to load into it (use --force, or start from an empty volume)" >&2
  exit 1
fi

# The dump grants to the app's database roles, which a new volume does not have yet. They are created without a
# password here; the api sets their passwords and grants when it starts.
for role in clevis_api clevis_worker; do
  echo "SELECT 'CREATE ROLE $role' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '$role') \\gexec" |
    docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -q -U "$POSTGRES_USER" "$POSTGRES_DB"'
done

docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -q -U "$POSTGRES_USER" "$POSTGRES_DB"' < "$work/clevis.sql"
echo "restore: database loaded from $archive"
echo "restore: now start the stack: docker compose up -d"
