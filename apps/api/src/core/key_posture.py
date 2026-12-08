"""One-time startup notice when JOB_SECRET_KEY is short.

The key is stretched with PBKDF2 before use, so a short one still works; but it is the only secret protecting
every saved token, notification URL and stored GitHub App key, so a guessable one weakens all of them. It is a
warning, not a refusal: refusing would stop an existing deployment from booting on its next restart, and
replacing the key makes what is stored undecryptable (see src/cli/rotate_secret_key.py for a safe rotation)."""

import logging

logger = logging.getLogger(__name__)

MIN_RECOMMENDED_LENGTH = 32

WARNING = (
    "JOB_SECRET_KEY is only %d characters; at least %d are recommended (generate one with: openssl rand -hex 32). "
    "It protects every saved token and notification URL. Rotate it without losing data by following "
    "src/cli/rotate_secret_key.py."
)


def warn_if_job_secret_key_short(key: str) -> bool:
    """Log the notice and return True when `key` is shorter than the recommended length."""
    if len(key) >= MIN_RECOMMENDED_LENGTH:
        return False
    logger.warning(WARNING, len(key), MIN_RECOMMENDED_LENGTH)
    return True
