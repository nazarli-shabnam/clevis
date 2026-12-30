import os
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, field_validator
from dotenv import dotenv_values
from pydantic_settings import BaseSettings, SettingsConfigDict

AUTH_SECRET_MIN_LENGTH = 32
AUTH_SECRET_TOO_SHORT = (
    f"AUTH_SECRET must be at least {AUTH_SECRET_MIN_LENGTH} characters (generate one with: openssl rand -hex 32)"
)

CORS_WILDCARD_REJECTED = (
    'CORS_ORIGINS must list the UI origins explicitly (e.g. ["https://clevis.example.com"]); "*" is not allowed '
    "because the API sends credentialed responses"
)

_root = Path(__file__).resolve().parent
_env_file: str | None = None
while _root != _root.parent:
    candidate = _root / ".env"
    if candidate.exists():
        _env_file = str(candidate)
        break
    _root = _root.parent


def export_previous_keys(env_file: str | None) -> None:
    """checks.crypto reads the retired keys from the process environment, but a process started from source only
    has `.env` read by Settings, so JOB_SECRET_KEY_PREVIOUS set there alone would be invisible to decryption and
    to the rotation command. An environment value (Docker passes one) always wins."""
    if env_file and "JOB_SECRET_KEY_PREVIOUS" not in os.environ:
        value = dotenv_values(env_file).get("JOB_SECRET_KEY_PREVIOUS")
        if value:
            os.environ["JOB_SECRET_KEY_PREVIOUS"] = value


class Settings(BaseSettings):
    # Required secrets — no defaults.
    database_url: SecretStr
    job_secret_key: SecretStr   # Fernet key for saved-token + job token encryption
    auth_secret: SecretStr      # JWT signing secret
    redis_url: SecretStr        # SecretStr: a production URL may embed AUTH credentials

    # Deploy-time config. cors_origins (a security boundary) and github_api_base (where tokens
    # are sent) are read at startup, never runtime-editable.
    github_api_base: str = "https://api.github.com"
    cors_origins: list[str] = ["http://localhost:3000"]  # CORS_ORIGINS env value is parsed as JSON

    # GitHub App: optional; the github_app service raises a clear error if used while unconfigured.
    github_app_id: str | None = None
    # Public App slug. Optional: when unset it is read once from GitHub's `GET /app` (see github_app.get_app_slug_state).
    github_app_slug: str | None = None
    github_app_client_id: str | None = None
    github_app_private_key: SecretStr | None = None
    github_app_client_secret: SecretStr | None = None
    github_app_webhook_secret: SecretStr | None = None
    # Shared with the worker only: lets it fetch a fresh installation token for a running job (routers/internal_jobs.py).
    worker_api_token: SecretStr | None = None
    # Read-only scrape credential for GET /internal/metrics (routers/operator_health.py). Deliberately not
    # WORKER_API_TOKEN: that one can mint GitHub installation tokens, a metrics scraper must not hold it.
    metrics_api_token: SecretStr | None = None

    # Session cookie defaults are production-safe (HTTPS). Set session_cookie_secure=false for local
    # http, session_cookie_samesite="none" when the UI and API are on different sites.
    session_cookie_secure: bool = True
    session_cookie_samesite: str = "lax"
    session_cookie_domain: str | None = None

    # SMTP: optional; if unset, register() still creates the account, it just stays unverified.
    smtp_host: str | None = None
    smtp_port: int = 587
    # How the connection is secured: "starttls" (upgrade after connecting; port 587), "ssl" (implicit TLS from the
    # first byte; port 465) or "none" (plaintext, for a trusted internal relay only).
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    smtp_from: str | None = None

    model_config = SettingsConfigDict(env_file=_env_file, extra="ignore", hide_input_in_errors=True)

    @field_validator("auth_secret")
    @classmethod
    def _auth_secret_long_enough(cls, v: SecretStr) -> SecretStr:
        # It signs every session JWT (HS256), so a short value can be brute-forced offline from one cookie.
        if len(v.get_secret_value()) < AUTH_SECRET_MIN_LENGTH:
            raise ValueError(AUTH_SECRET_TOO_SHORT)
        return v

    @field_validator("cors_origins")
    @classmethod
    def _cors_origins_are_explicit(cls, v: list[str]) -> list[str]:
        # The API allows credentials, and with credentials Starlette answers a "*" entry by echoing back
        # whatever Origin the browser sent, so any site could read cookie-authenticated GETs (/auth/me, ...).
        # An origin pasted from the address bar often ends in "/". Browsers send Origin without
        # it, so a slashed entry never matches a preflight, and emailed links built on the first
        # entry gain a double slash. Normalise once here so every consumer sees the bare origin.
        origins = [origin.strip().rstrip("/") for origin in v]
        # Checked after normalising: "*/" must not slip past and then become "*".
        if "*" in origins:
            raise ValueError(CORS_WILDCARD_REJECTED)
        return origins

    @field_validator("github_app_private_key")
    @classmethod
    def _unescape_private_key_newlines(cls, v: SecretStr | None) -> SecretStr | None:
        # A PEM can't span several lines in an env file, so it is supplied on one line with a literal
        # backslash-n between the lines (and some platforms hand it over that way even when quoted).
        # Restore the real newlines.
        if v is None:
            return v
        return SecretStr(v.get_secret_value().strip().replace("\\n", "\n"))


export_previous_keys(_env_file)
settings = Settings()
