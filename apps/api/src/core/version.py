"""Single source for the API version (the FastAPI app and the evidence bundle manifest)."""

import os

VERSION = "0.1.0"

# Which build is running, set as image build arguments by release.yml (apps/api/Dockerfile). A build from source
# says "unknown".

BUILD_VERSION = os.environ.get("CLEVIS_BUILD_VERSION") or "unknown"
BUILD_COMMIT = os.environ.get("CLEVIS_BUILD_COMMIT") or "unknown"
