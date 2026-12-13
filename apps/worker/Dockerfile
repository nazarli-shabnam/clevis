# Pinned by digest (the tag stays for readability); Dependabot's docker ecosystem bumps both.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
WORKDIR /app
# Every dependency, exact version and release-file hash (scripts/compile-requirements.sh): a tampered or
# substituted package fails the build instead of shipping.
COPY apps/worker/requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
COPY packages/checks /app/packages/checks
# The local package is built with the hash-checked tools below instead of letting pip fetch an unchecked build
# backend into an isolated environment; its own dependencies are already in the lock above.
RUN pip install --no-cache-dir --require-hashes -r /app/packages/checks/build-requirements.lock     && pip install --no-cache-dir --no-build-isolation --no-deps /app/packages/checks
COPY apps/worker/src ./src
COPY apps/worker/entrypoint.sh .
ENV PYTHONPATH=/app/src
# a+rX: COPY keeps the checkout's file modes, so a strict umask (0600/0700) must not make the
# source unreadable to the unprivileged user below.
RUN chmod +x entrypoint.sh && chmod -R a+rX /app
# Run as an unprivileged user: the only files the worker writes are its heartbeat files in
# /tmp (checked by the compose healthcheck). Source and site-packages stay root-owned, and
# bytecode isn't written at runtime since /app isn't writable.
ENV PYTHONDONTWRITEBYTECODE=1
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --create-home --shell /usr/sbin/nologin app
USER app
ENTRYPOINT ["./entrypoint.sh"]
