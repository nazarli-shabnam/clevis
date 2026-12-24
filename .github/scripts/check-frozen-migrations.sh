#!/bin/sh
# A migration that is on the base branch may already have run on a deployed database, which records only its
# revision id. Renaming, renumbering, editing or deleting it leaves that database silently out of step, so a
# change may only add migration files. Usage: check-frozen-migrations.sh <base-commit>
set -eu
changed=$(git diff --name-status --no-renames "$1" HEAD -- apps/api/alembic/versions)
frozen=$(printf '%s\n' "$changed" | grep -v -e '^A' -e '^$' || true)
if [ -n "$frozen" ]; then
  echo "ERROR: existing migrations were changed (M) or removed or renamed (D). Add a new migration instead:" >&2
  printf '%s\n' "$frozen" >&2
  exit 1
fi
echo "existing migrations are unchanged"
