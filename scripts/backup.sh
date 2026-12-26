#!/usr/bin/env sh
# Backs up a Compose deployment: the Postgres database AND the two generated-secret volumes, in one archive.
#
# A database dump alone is not a backup: without the job-secret volume every saved token and notification
# destination is undecryptable, and without auth-secret everyone is signed out (see docs/self-hosting.md,
# "Backup and restore"). Run from anywhere on the host that runs the stack:
#
#   sh scripts/backup.sh [--keep N] [output-dir]  # default: backups/ in this repo; set COMPOSE_FILE for override files
#
# Writes <output-dir>/clevis-backup-<UTC timestamp>.tgz (mode 0600, it holds both secrets: store it like a
# password), refuses to overwrite an existing archive, and prints what it saved. With --keep N (positive integer),
# removes older clevis-backup-*.tgz archives in <output-dir> after a successful write, keeping the N newest.
# Restore with scripts/restore.sh.
# Your .env is not included: keep it with the archive (the DB_* and GITHUB_APP_* values are not stored in the stack).
set -eu
umask 077

KEEP=""
KEEP_SET=0
OUT_DIR=""
while [ $# -gt 0 ]; do
  case "$1" in
    --keep)
      [ $# -ge 2 ] || { echo "backup: --keep requires a positive integer" >&2; exit 1; }
      KEEP=$2
      KEEP_SET=1
      shift 2
      ;;
    --keep=*)
      KEEP=${1#--keep=}
      KEEP_SET=1
      shift
      ;;
    --)
      shift
      while [ $# -gt 0 ]; do
        [ -z "$OUT_DIR" ] || { echo "backup: unexpected extra argument '$1'" >&2; exit 1; }
        OUT_DIR=$1
        shift
      done
      ;;
    -*)
      echo "backup: unknown option '$1'" >&2
      exit 1
      ;;
    *)
      [ -z "$OUT_DIR" ] || { echo "backup: unexpected extra argument '$1'" >&2; exit 1; }
      OUT_DIR=$1
      shift
      ;;
  esac
done

if [ "$KEEP_SET" -eq 1 ]; then
  RAW_KEEP=$KEEP
  case "$KEEP" in
    *[!0-9]*|"")
      echo "backup: --keep requires a positive integer (>= 1), got '$RAW_KEEP'" >&2
      exit 1
      ;;
  esac
  # Strip leading zeros before any shell arithmetic so 08/010 are not treated as octal and 00 is rejected.
  while [ "${KEEP#0}" != "$KEEP" ]; do
    KEEP=${KEEP#0}
  done
  if [ -z "$KEEP" ]; then
    echo "backup: --keep requires a positive integer (>= 1), got '$RAW_KEEP'" >&2
    exit 1
  fi
  # Guard against 32/64-bit integer wrap before arithmetic conversion (e.g. 18446744073709551617 wrapping to 1).
  if [ "${#KEEP}" -le 9 ]; then
    KEEP=$((KEEP + 0))
  fi
fi

# Made absolute before the cd below, so a relative directory means the one it was typed in.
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

mkdir -p "$OUT_DIR"
lock_dir="$OUT_DIR/.clevis-backup.lock"
lock_held=0
work=""
tmp=""
cleanup() {
  rc=$?
  [ -z "$tmp" ] || rm -f "$tmp"
  [ -z "$work" ] || rm -rf "$work"
  if [ "$lock_held" -eq 1 ]; then
    rmdir "$lock_dir" 2>/dev/null || true
    lock_held=0
  fi
  return "$rc"
}
trap cleanup EXIT
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM

# Serialize archive creation through pruning per output directory so overlapping runs cannot delete each other's backups.
while ! mkdir "$lock_dir" 2>/dev/null; do
  sleep 0.1 2>/dev/null || sleep 1
done
lock_held=1

stamp=$(date -u +%Y%m%dT%H%M%SZ)
archive="$OUT_DIR/clevis-backup-$stamp.tgz"
[ ! -e "$archive" ] || { echo "backup: $archive already exists; refusing to overwrite it" >&2; exit 1; }

work=$(mktemp -d)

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
[ -e "$archive" ] && [ ! -e "$tmp" ] || { echo "backup: could not write $archive" >&2; exit 1; }
tmp=""

echo "backup: saved $archive ($(wc -c < "$archive" | tr -d ' ') bytes)"
echo "  database:   clevis.sql ($(wc -c < "$work/clevis.sql" | tr -d ' ') bytes)"
echo "  secrets:    job-secret and auth-secret volumes"
echo "  keep it:    the archive holds both secrets; store it like a password, with your .env"

if [ "$KEEP_SET" -eq 1 ] && [ "${#KEEP}" -le 9 ]; then
  count=0
  for f in "$OUT_DIR"/clevis-backup-*.tgz; do
    [ -f "$f" ] && count=$((count + 1))
  done
  pruned=0
  if [ "$count" -gt "$KEEP" ]; then
    to_remove=$((count - KEEP))
    for f in "$OUT_DIR"/clevis-backup-*.tgz; do
      [ "$to_remove" -gt 0 ] || break
      [ -f "$f" ] || continue
      [ "$f" != "$archive" ] || continue
      rm -f "$f"
      pruned=$((pruned + 1))
      to_remove=$((to_remove - 1))
    done
  fi
  if [ "$pruned" -gt 0 ]; then
    echo "  pruned:     $pruned older archive(s) (kept latest $KEEP)"
  fi
fi
