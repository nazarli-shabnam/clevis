#!/usr/bin/env sh
# Backs up a Compose deployment: the Postgres database AND the two generated-secret volumes, in one archive.
#
# A database dump alone is not a backup: without the job-secret volume every saved token and notification
# destination is undecryptable, and without auth-secret everyone is signed out (see docs/self-hosting.md,
# "Backup and restore"). Run from anywhere on the host that runs the stack:
#
#   sh scripts/backup.sh [output-dir]        # default: backups/ in this repo; set COMPOSE_FILE for override files
#
# Writes <output-dir>/clevis-backup-<UTC timestamp>.tgz (mode 0600, it holds both secrets: store it like a
# password), refuses to overwrite an existing archive, and prints what it saved. Restore with scripts/restore.sh.
# Your .env is not included: keep it with the archive (the DB_* and GITHUB_APP_* values are not stored in the stack).
set -eu
umask 077
# Git Bash on Windows would rewrite container paths such as /v into V:/ before docker sees them.
export MSYS_NO_PATHCONV=1

# Made absolute before the cd below, so a relative directory means the one it was typed in.
OUT_DIR=${1:-}
case $OUT_DIR in ""|/*) ;; *) OUT_DIR=$PWD/$OUT_DIR ;; esac
cd "$(dirname "$0")/.."
OUT_DIR=${OUT_DIR:-$PWD/backups}
# busybox only reads the volumes; pinned by tag, override to use an image you already have.
HELPER_IMAGE=${BACKUP_HELPER_IMAGE:-busybox:1.38}

project=$(docker compose config | sed -n 's/^name: *//p' | head -n 1)
[ -n "$project" ] || { echo "backup: could not read the Compose project name (is docker compose v2 installed?)" >&2; exit 1; }
for v in job-secret auth-secret; do
  docker volume inspect "${project}_$v" >/dev/null 2>&1 \
    || { echo "backup: volume ${project}_$v does not exist: has this stack ever been started?" >&2; exit 1; }
done
docker compose exec -T db true >/dev/null 2>&1 \
  || { echo "backup: the db service is not running (docker compose up -d db)" >&2; exit 1; }

stamp=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$OUT_DIR"
archive="$OUT_DIR/clevis-backup-$stamp.tgz"
[ ! -e "$archive" ] || { echo "backup: $archive already exists; refusing to overwrite it" >&2; exit 1; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT INT TERM

# --clean --if-exists is deliberately not used: restore.sh loads into an empty database and stops on any error.
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$work/clevis.sql"
[ -s "$work/clevis.sql" ] || { echo "backup: pg_dump produced no output" >&2; exit 1; }
for v in job-secret auth-secret; do
  # tar (not cp) so the app-uid ownership of the files survives the round trip.
  docker run --rm -v "${project}_$v:/v:ro" "$HELPER_IMAGE" tar cf - -C /v . > "$work/$v.tar"
  [ -s "$work/$v.tar" ] || { echo "backup: could not read volume ${project}_$v" >&2; exit 1; }
done
{
  echo "clevis backup"
  echo "created: $stamp"
  echo "project: $project"
  echo "contents: clevis.sql job-secret.tar auth-secret.tar"
} > "$work/MANIFEST.txt"

# Write beside the destination and rename, so an interrupted run never leaves a half-written archive under the final name.
tmp="$archive.partial"
tar czf "$tmp" -C "$work" MANIFEST.txt clevis.sql job-secret.tar auth-secret.tar
mv -n "$tmp" "$archive"
[ -e "$archive" ] && [ ! -e "$tmp" ] || { rm -f "$tmp"; echo "backup: could not write $archive" >&2; exit 1; }

echo "backup: saved $archive ($(wc -c < "$archive" | tr -d ' ') bytes)"
echo "  database:   clevis.sql ($(wc -c < "$work/clevis.sql" | tr -d ' ') bytes)"
echo "  secrets:    job-secret and auth-secret volumes"
echo "  keep it:    the archive holds both secrets; store it like a password, with your .env"
