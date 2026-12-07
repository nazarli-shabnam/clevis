#!/usr/bin/env sh
# Regenerates the hash-pinned lock files the images install from:
#   apps/api/requirements.lock, apps/worker/requirements.lock           (every runtime dependency, direct and transitive)
#   packages/checks/build-requirements.lock                             (the build tools of the local clevis-checks package)
# Each entry is an exact version with the hashes of its release files. The Dockerfiles install them with
# `pip install --require-hashes`, so a tampered or substituted package fails the image build instead of shipping.
# requirements.txt stays the human-edited list of direct pins (and what Dependabot bumps); the build tools are
# locked as well because pip would otherwise download them, unchecked, into an isolated build environment.
#
# Resolved inside the same Python image the Dockerfiles use, so the result matches what the images install on
# Linux whatever machine this runs on:  sh scripts/compile-requirements.sh
# After Dependabot bumps a requirements.txt, run it and commit the .lock files (a test checks they agree).
set -eu
cd "$(dirname "$0")/.."
IMAGE="python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
# `set -e` again inside the container shell: the outer one does not reach it, so without it a failed lock for one
# file would be hidden by a later one succeeding and leave a stale file behind a zero exit status.
MSYS_NO_PATHCONV=1 docker run --rm -v "$PWD:/w" -w /w "$IMAGE" sh -c '
  set -e
  pip install --quiet --no-cache-dir pip-tools==7.4.1
  for src in apps/api/requirements apps/worker/requirements packages/checks/build-requirements; do
    pip-compile --quiet --generate-hashes --strip-extras --allow-unsafe --output-file "$src.lock" "$src.txt"
  done
'
