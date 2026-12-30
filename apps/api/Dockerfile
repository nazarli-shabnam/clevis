# Pinned by digest (the tag stays for readability); Dependabot's docker ecosystem bumps both.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
WORKDIR /app
# Every dependency, exact version and release-file hash (scripts/compile-requirements.sh): a tampered or
# substituted package fails the build instead of shipping.
COPY apps/api/requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
COPY apps/api/src ./src
COPY apps/api/alembic ./alembic
COPY apps/api/alembic.ini .
COPY apps/api/entrypoint.sh .
COPY packages/checks /app/packages/checks
# The local package is built with the hash-checked tools below instead of letting pip fetch an unchecked build
# backend into an isolated environment; its own dependencies are already in the lock above.
RUN pip install --no-cache-dir --require-hashes -r /app/packages/checks/build-requirements.lock     && pip install --no-cache-dir --no-build-isolation --no-deps /app/packages/checks
# a+rX: COPY keeps the checkout's file modes, so a strict umask (0600/0700) must not make the
# source unreadable to the unprivileged user below.
RUN chmod +x entrypoint.sh && chmod -R a+rX /app
# Run as an unprivileged user: nothing here writes outside /tmp, and 8080 is above 1024.
# Source and site-packages stay root-owned (read-only to the app), and bytecode isn't written
# at runtime since /app isn't writable.
ENV PYTHONDONTWRITEBYTECODE=1
# Which build this is, shown in Settings -> System status and the clevis_build_info metric.
ARG CLEVIS_BUILD_VERSION=unknown
ARG CLEVIS_BUILD_COMMIT=unknown
ENV CLEVIS_BUILD_VERSION=$CLEVIS_BUILD_VERSION
ENV CLEVIS_BUILD_COMMIT=$CLEVIS_BUILD_COMMIT
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --create-home --shell /usr/sbin/nologin app
USER app
EXPOSE 8080
ENTRYPOINT ["./entrypoint.sh"]
