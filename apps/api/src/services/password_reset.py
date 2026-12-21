"""Stateless, single-use password-reset tokens.

A token is a JWT signed with a key derived from ``AUTH_SECRET`` but different from the session-signing key, so
a reset token can never authenticate a request (and a session token can never reset a password). It carries the
user id, an expiry, and a fingerprint of the password hash and email current when it was issued: once the password changes
the fingerprint no longer matches, which is what makes it single-use without storing anything.
"""

import hashlib
import hmac
from datetime import datetime, timedelta, timezone

import jwt

from src.core.config import settings

TOKEN_TTL = timedelta(hours=1)
_ALGORITHM = "HS256"
_TYPE = "password-reset"
# Lets a signed-in account with no password (GitHub-only) set its first one through the same emailed-link page.
_SETUP_TYPE = "password-setup"


def _key() -> bytes:
    return hashlib.sha256(b"clevis-password-reset:" + settings.auth_secret.get_secret_value().encode()).digest()


def _fingerprint(password_hash: str | None, email: str) -> str:
    # The address is part of it so an email change also invalidates outstanding links to the old mailbox.
    # No password hashes to "" (a real hash is never empty), so a setup link dies once a password exists.
    return hashlib.sha256(f"{email.lower()}|{password_hash or ''}".encode()).hexdigest()[:32]


def make_token(user_id: int, password_hash: str, email: str) -> str:
    payload = {
        "typ": _TYPE,
        "sub": str(user_id),
        "pf": _fingerprint(password_hash, email),
        "exp": datetime.now(timezone.utc) + TOKEN_TTL,
    }
    return jwt.encode(payload, _key(), algorithm=_ALGORITHM)


def make_setup_token(user_id: int, email: str) -> str:
    """Single-use link for an account that has no password yet; it stops working once one is set."""
    payload = {
        "typ": _SETUP_TYPE,
        "sub": str(user_id),
        "pf": _fingerprint(None, email),
        "exp": datetime.now(timezone.utc) + TOKEN_TTL,
    }
    return jwt.encode(payload, _key(), algorithm=_ALGORITHM)


def _parse(token: str, typ: str) -> tuple[int, str] | None:
    try:
        payload = jwt.decode(token, _key(), algorithms=[_ALGORITHM])
        if payload.get("typ") != typ:
            return None
        return int(payload["sub"]), str(payload["pf"])
    except (jwt.InvalidTokenError, KeyError, ValueError):
        return None


def user_id_from_token(token: str) -> tuple[int, str] | None:
    """(user id, password-hash fingerprint) of a well-formed, unexpired token, else None."""
    return _parse(token, _TYPE)


def user_id_from_setup_token(token: str) -> tuple[int, str] | None:
    """Same as ``user_id_from_token`` for a first-password (setup) token."""
    return _parse(token, _SETUP_TYPE)


def matches_current_password(fingerprint: str, password_hash: str | None, email: str) -> bool:
    """False once the password or email has changed (the token was used or the mailbox replaced) or the account has no password."""
    return password_hash is not None and hmac.compare_digest(fingerprint, _fingerprint(password_hash, email))


def matches_no_password(fingerprint: str, password_hash: str | None, email: str) -> bool:
    """A setup token is good only while the account still has no password and the address is unchanged."""
    return password_hash is None and hmac.compare_digest(fingerprint, _fingerprint(None, email))
