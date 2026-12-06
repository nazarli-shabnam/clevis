#!/usr/bin/env sh
# Regenerates apps/api/requirements.lock and apps/worker/requirements.lock: every dependency, direct and
# transitive, pinned to an exact version with the hashes of its release files. The Dockerfiles install from
# these with `pip install --require-hashes`, so a tampered or substituted package fails the image build instead
# of shipping. requirements.txt stays the human-edited list of direct pins (and what Dependabot bumps).
#
# Resolved inside the same Python image the Dockerfiles use, so the result matches what the images install on
# Linux whatever machine this runs on:  sh scripts/compile-requirements.sh
# After Dependabot bumps a requirements.txt, run it and commit the .lock files (CI checks they agree).
set -eu
cd "$(dirname "$0")/.."
IMAGE="python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
MSYS_NO_PATHCONV=1 docker run --rm -v "$PWD:/w" -w /w "$IMAGE" sh -c '
  pip install --quiet --no-cache-dir pip-tools==7.4.1 &&
  for app in api worker; do
    pip-compile --quiet --generate-hashes --strip-extras --allow-unsafe \
      --output-file "apps/$app/requirements.lock" "apps/$app/requirements.txt"
  done
'
