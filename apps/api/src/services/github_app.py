"""GitHub App authentication — mint short-lived installation access tokens.

A GitHub App authenticates in two steps:
  1. The App proves it is itself with a short-lived **App JWT** (RS256, signed with the App's
     private key, `iss` = App ID, max 10-minute lifetime).
  2. That JWT is exchanged for a per-**installation** access token via
     `POST /app/installations/{id}/access_tokens`. Installation tokens expire after ~1 hour.

This module owns step 1 + 2 and caches installation tokens in-process until shortly before they
expire. Tokens are never persisted. The GITHUB_APP_* settings must be configured to use it
(see `src.core.config.Settings`); otherwise `GitHubAppNotConfigured` is raised.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime

import httpx
import jwt
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from src.core.config import settings
from src.services import github_app_credentials
from src.services.app_permissions import WRITE_ONLY_PERMISSIONS

logger = logging.getLogger(__name__)

# GitHub rejects App JWTs with a lifetime over 10 minutes; stay comfortably under.
_APP_JWT_TTL_SECONDS = 540  # 9 minutes
# Backdate `iat` to tolerate small clock skew between us and GitHub.
_APP_JWT_BACKDATE_SECONDS = 60
# Refresh an installation token slightly before GitHub's stated expiry to avoid edge races.
_TOKEN_EXPIRY_MARGIN_SECONDS = 60
# A token baked into a background job must outlive the worker's whole retry budget (~23 min of backoff,
# see worker.MAX_RETRIES) plus the run itself, so a cached token with less than this left is not reused.
JOB_TOKEN_MIN_TTL_SECONDS = 30 * 60
# One scan makes hundreds of GitHub calls over several minutes with a single token, so a cached token that is
# about to expire is not reused for it: the late calls would 401 and be stored as errored checks.
SCAN_TOKEN_MIN_TTL_SECONDS = 10 * 60


class GitHubAppNotConfigured(RuntimeError):
    """Raised when the GitHub App settings (id + private key) are not configured."""


@dataclass
class _CachedToken:
    token: str
    expires_at: float  # epoch seconds (GitHub's stated expiry)
    # For a read-only token, the exact permission set it was minted with; None for a full token.
    permissions: tuple[tuple[str, str], ...] | None = None


def _permission_key(permissions: dict | None) -> tuple[tuple[str, str], ...] | None:
    return None if permissions is None else tuple(sorted((str(k), str(v)) for k, v in permissions.items()))


_cache: dict[int, _CachedToken] = {}
# Tokens minted with every granted permission lowered to read (see read_only_permissions), for work that only reads.
_cache_read_only: dict[int, _CachedToken] = {}
_lock = threading.Lock()
# One mint lock per installation_id, so a stampede for the same uncached
# installation collapses into a single GitHub call without serialising mints for
# *other* installations (which holding _lock across the HTTP POST used to do).
_mint_locks: dict[object, threading.Lock] = {}
_generations: dict[int, int] = {}  # bumped by forget_installation_tokens; guards cache insertion against in-flight mints


def _require_config() -> tuple[str, str]:
    app_id = github_app_credentials.app_id()
    private_key = github_app_credentials.private_key()
    if not app_id or not private_key:
        raise GitHubAppNotConfigured(
            "GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY must be set (or the App created from Settings) to use GitHub App auth"
        )
    return app_id, private_key


def warn_if_private_key_invalid() -> None:
    """Log once at startup if GITHUB_APP_PRIVATE_KEY is set but is not a PEM private key.

    Otherwise the mistake only surfaces at the first installation-token request, as an org that looks
    empty or a 5xx. Deliberately a log line, not a startup failure: the rest of Clevis works without the App."""
    key = github_app_credentials.private_key()
    if not key:
        return
    try:
        load_pem_private_key(key.encode(), password=None)
    except Exception as exc:
        logger.error(
            "GITHUB_APP_PRIVATE_KEY is set but is not a valid PEM private key (%s). Put the whole .pem on one line "
            'in double quotes with a literal backslash-n between lines, e.g. '
            'GITHUB_APP_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----\\n...\\n-----END RSA PRIVATE KEY-----". '
            "GitHub App sign-in and installation tokens will fail until fixed.",
            exc,
        )


def generate_app_jwt(*, now: int | None = None, credentials: tuple[str, str] | None = None) -> str:
    """Return an RS256 JWT identifying the App itself (used to request installation tokens)."""
    app_id, private_key = credentials or _require_config()
    issued = int(now if now is not None else time.time())
    payload = {
        "iat": issued - _APP_JWT_BACKDATE_SECONDS,
        "exp": issued + _APP_JWT_TTL_SECONDS,
        "iss": app_id,
    }
    return jwt.encode(payload, private_key, algorithm="RS256")


def read_only_permissions(granted: dict | None) -> dict | None:
    """`granted` (an installation's permissions as last observed) with every level lowered to ``read``: what a
    token for work that only reads needs. A permission GitHub only offers at ``write`` (``workflows``) is left
    out: it has no ``read`` level, and asking for one would make every narrowed mint fail and fall back to the
    full token. None when nothing is known, which means "do not narrow"."""
    narrowed = {name: "read" for name in (granted or {}) if name not in WRITE_ONLY_PERMISSIONS}
    return narrowed or None


def forget_installation_tokens(installation_id: int) -> None:
    """Drop this installation's cached tokens (full and read-only). Called when its permissions change, so a
    token minted before a grant is not handed out for the rest of its lifetime without the new permission."""
    with _lock:
        _cache.pop(installation_id, None)
        _cache_read_only.pop(installation_id, None)
        # A mint already in flight was requested under the old permissions: it must not be cached afterwards.
        _generations[installation_id] = _generations.get(installation_id, 0) + 1


def _request_installation_token(installation_id: int, permissions: dict | None = None) -> _CachedToken:
    app_jwt = generate_app_jwt()
    url = f"{settings.github_api_base}/app/installations/{installation_id}/access_tokens"
    headers = {
        "Authorization": f"Bearer {app_jwt}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(timeout=20) as client:
        resp = client.post(url, headers=headers, json={"permissions": permissions} if permissions else None)
    resp.raise_for_status()
    data = resp.json()
    # GitHub returns ISO-8601 with a trailing "Z"; normalise for fromisoformat.
    expires_at = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
    return _CachedToken(token=data["token"], expires_at=expires_at.timestamp())


def get_installation(installation_id: int) -> dict:
    """Look up an installation by ID using the App's own JWT (not an installation
    token) — used to verify a client-supplied installation_id is real and confirm
    which account it actually belongs to, before trusting it. Raises
    httpx.HTTPStatusError (404 if the installation doesn't exist) or
    GitHubAppNotConfigured."""
    app_jwt = generate_app_jwt()
    url = f"{settings.github_api_base}/app/installations/{installation_id}"
    headers = {
        "Authorization": f"Bearer {app_jwt}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(timeout=20) as client:
        resp = client.get(url, headers=headers)
    resp.raise_for_status()
    return resp.json()


def list_installations(*, max_pages: int = 20) -> list[dict]:
    """Every installation of the App (``GET /app/installations``, App JWT), each with ``id``, ``account`` and
    ``suspended_at``. Raises like ``get_installation``; a listing longer than ``max_pages`` pages is refused
    rather than returned short, since a missing installation reads as "gone on GitHub"."""
    headers = {
        "Authorization": f"Bearer {generate_app_jwt()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    out: list[dict] = []
    with httpx.Client(timeout=20) as client:
        for page in range(1, max_pages + 1):
            resp = client.get(
                f"{settings.github_api_base}/app/installations", headers=headers, params={"per_page": 100, "page": page}
            )
            resp.raise_for_status()
            batch = resp.json()
            out.extend(batch)
            if len(batch) < 100:
                return out
    raise ValueError("The App has more installations than Clevis lists in one pass.")


def get_app() -> dict:
    """The App itself (``GET /app``, App JWT): its registered ``permissions`` and ``owner``. What the App
    requests bounds what any installation can be granted. Raises like ``get_installation``."""
    headers = {
        "Authorization": f"Bearer {generate_app_jwt()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(timeout=10) as client:
        resp = client.get(f"{settings.github_api_base}/app", headers=headers)
    resp.raise_for_status()
    return resp.json()


def delete_installation(installation_id: int) -> None:
    """Uninstall the App via GitHub's App API -- a real revocation, not just removing our
    own DB row. A 404 (already uninstalled) is treated as success, since the end state is
    "no installation" either way. Raises for any other error; callers must not delete the
    local DB row on those, or Clevis's record could silently go out of sync."""
    app_jwt = generate_app_jwt()
    url = f"{settings.github_api_base}/app/installations/{installation_id}"
    headers = {
        "Authorization": f"Bearer {app_jwt}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(timeout=20) as client:
        resp = client.delete(url, headers=headers)
    if resp.status_code == 404:
        return
    resp.raise_for_status()


def _cached_token(
    installation_id: int, min_ttl_seconds: int = _TOKEN_EXPIRY_MARGIN_SECONDS, cache: dict[int, _CachedToken] | None = None
) -> str | None:
    with _lock:
        cached = (_cache if cache is None else cache).get(installation_id)
    if cached and cached.expires_at - min_ttl_seconds > time.time():
        return cached.token
    return None


def get_installation_token(
    installation_id: int,
    min_ttl_seconds: int = _TOKEN_EXPIRY_MARGIN_SECONDS,
    *,
    read_only_permissions: dict | None = None,
) -> str:
    """Return a valid installation access token, minting and caching it as needed.

    A cached token with less than ``min_ttl_seconds`` left is replaced by a fresh mint (pass
    ``JOB_TOKEN_MIN_TTL_SECONDS`` when the token is stored in a job payload).

    ``read_only_permissions`` (from read_only_permissions()) asks GitHub for a token limited to those
    permissions, for work that only reads (scans, backfills), so a leaked or over-reaching token can't write.
    If GitHub refuses the narrowed request (a permission no longer granted, 403/422) the full token is used
    instead, so narrowing can only reduce access, never break a request that worked.

    The blocking mint (`_request_installation_token` -- an httpx POST to GitHub,
    up to a 20s timeout) is done *outside* `_lock`. Holding the shared cache lock
    across that call serialised token resolution for every installation behind a
    single slow GitHub response. A per-installation `_mint_locks` entry still
    collapses a concurrent stampede for the same uncached installation into one
    mint, and the cache is re-checked after acquiring it."""
    if read_only_permissions:
        try:
            return _get_token(installation_id, min_ttl_seconds, _cache_read_only, read_only_permissions)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (403, 422):
                raise
            logger.warning("Could not mint a read-only token for installation %s; using the full one", installation_id)
    return _get_token(installation_id, min_ttl_seconds, _cache, None)


def _get_token(
    installation_id: int, min_ttl_seconds: int, cache: dict[int, _CachedToken], permissions: dict | None
) -> str:
    # The default cache keeps the original two-argument call (tests and callers patch _cached_token).
    lookup = (installation_id, min_ttl_seconds) if cache is _cache else (installation_id, min_ttl_seconds, cache)
    wanted = _permission_key(permissions)

    def reusable() -> str | None:
        # A read-only token is only reused for the same permission set: one minted from an older grant must not
        # answer a request made after a grant changed, even when the cache generation check let it be stored.
        if permissions is not None:
            # Decide on the one entry read here: a second lookup could see a concurrent mint's other permission set.
            with _lock:
                held = cache.get(installation_id)
            fresh_enough = held is not None and held.expires_at - min_ttl_seconds > time.time()
            return held.token if held is not None and fresh_enough and held.permissions == wanted else None
        return _cached_token(*lookup)

    hit = reusable()
    if hit is not None:
        return hit

    lock_key: object = installation_id if permissions is None else (installation_id, "read-only")
    with _lock:
        mint_lock = _mint_locks.setdefault(lock_key, threading.Lock())

    with mint_lock:
        # Another thread may have minted while we waited for mint_lock.
        hit = reusable()
        if hit is not None:
            return hit
        with _lock:
            generation = _generations.get(installation_id, 0)
        fresh = (
            _request_installation_token(installation_id)
            if permissions is None
            else _request_installation_token(installation_id, permissions)
        )
        with _lock:
            # Skip caching when the installation's permissions changed during the mint; this caller still gets
            # the token it asked for, the next one mints under the new grant.
            if _generations.get(installation_id, 0) == generation:
                fresh.permissions = wanted
                cache[installation_id] = fresh
        return fresh.token


def token_expires_at(token: str) -> float | None:
    """When ``token`` expires (epoch seconds) if this process minted it, or None for any other token (a PAT).

    Lets a job payload carry the real expiry of the installation token it embeds, so the worker can refuse to
    run (or retry) a job whose token has lapsed instead of failing with an opaque 401."""
    with _lock:
        return next((c.expires_at for c in (*_cache.values(), *_cache_read_only.values()) if c.token == token), None)


def get_user_login_by_id(installation_token: str, github_user_id: int) -> str | None:
    """The login GitHub currently gives the account with this immutable id, or None if no such
    account exists. Logins are mutable and reusable, so identity checks key on the id and use this
    only to learn what name to ask GitHub about."""
    url = f"{settings.github_api_base}/user/{github_user_id}"
    headers = {
        "Authorization": f"Bearer {installation_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(timeout=20) as client:
        resp = client.get(url, headers=headers)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    login = resp.json().get("login")
    return login if isinstance(login, str) and login else None


@dataclass(frozen=True)
class OrgMembershipLookup:
    """What GitHub said about one user's membership of one org. ``state`` is ``active`` (role and the org's id
    are set), ``absent`` (GitHub says they are not a member, or only invited) or ``unknown`` (GitHub answered
    404 to a token that could not have seen the membership either way)."""

    state: str
    role: str | None = None
    org_id: int | None = None


_ORG_READ_SCOPES = frozenset({"read:org", "write:org", "admin:org"})


def lookup_org_membership(
    token: str, org_login: str, username: str, *, absent_needs_scope_proof: bool = False
) -> OrgMembershipLookup:
    """``GET /orgs/{org}/memberships/{user}`` with `token`.

    GitHub answers 404 both for "not a member" and for "this token may not see memberships", so for a personal
    access token (``absent_needs_scope_proof=True``) a 404 counts as ``absent`` only when the response shows the
    token carries an org-read scope (``X-OAuth-Scopes``); a fine-grained token, which sends no scope header, gets
    ``unknown``. An installation token needs no proof (the App's "Members: read" permission is what is checked)."""
    url = f"{settings.github_api_base}/orgs/{org_login}/memberships/{username}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(timeout=20) as client:
        resp = client.get(url, headers=headers)
    if resp.status_code == 404:
        if not absent_needs_scope_proof:
            return OrgMembershipLookup("absent")
        scopes = {s.strip() for s in resp.headers.get("X-OAuth-Scopes", "").split(",")}
        return OrgMembershipLookup("absent" if scopes & _ORG_READ_SCOPES else "unknown")
    resp.raise_for_status()
    data = resp.json()
    if data.get("state") != "active":
        return OrgMembershipLookup("absent")
    org_id = (data.get("organization") or {}).get("id")
    return OrgMembershipLookup("active", data.get("role"), org_id if isinstance(org_id, int) else None)


def get_org_membership_role(installation_token: str, org_login: str, username: str) -> str | None:
    """Ask GitHub, authenticated as the App installation (not a user token), what role
    `username` holds in `org_login` -- "admin" | "member" -- or None if they have no
    active membership visible to the installation. Requires the App's "Members: read"
    permission. Used to bootstrap a brand-new Org/OrgMembership at install-sync time
    without needing the caller's OAuth user token."""
    return lookup_org_membership(installation_token, org_login, username).role


def credentials_configured() -> bool:
    """Whether the App's id and private key are set (what minting tokens needs)."""
    return bool(github_app_credentials.app_id() and github_app_credentials.private_key())


# GET /app is cached because the slug is requested by an unauthenticated endpoint: a hit lasts an
# hour (so a deleted App is noticed within that), a failure or rejection a minute so it is rechecked
# without a request flood.
_SLUG_TTL_SECONDS = 3600
_SLUG_MISS_TTL_SECONDS = 60
# (App credentials it was read with, slug, rejected, monotonic expiry). Keyed by credentials so a lookup
# for a replaced App is never served for its successor, also when it was replaced by another process.
_slug_cache: tuple[tuple[str | None, str | None], str | None, bool, float] | None = None
# Serialises the GET /app lookup itself (not just the cache value) so concurrent misses share one call.
# Separate from _lock, which must never be held across an HTTP request.
_slug_lookup_lock = threading.Lock()


def is_rejection(exc: Exception) -> bool:
    """Whether GitHub refused the App's own JWT: the App was deleted (404) or its key revoked (401).
    An outage or rate limit is not a rejection."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 404)


def _fresh_cached_slug(app: tuple[str | None, str | None]) -> tuple[str | None, bool] | None:
    with _lock:
        cached = _slug_cache
    if cached is None or cached[0] != app or time.monotonic() >= cached[3]:
        return None
    return cached[1], cached[2]


def get_app_slug() -> str | None:
    """The App's public slug, or None. See ``get_app_slug_status``."""
    return get_app_slug_status()[0]


def get_app_slug_status() -> tuple[str | None, bool]:
    """``(slug, rejected)``: ``get_app_slug_state`` without the in-progress flag."""
    return get_app_slug_state()[:2]


def get_app_slug_state() -> tuple[str | None, bool, bool]:
    """``(slug, rejected, checking)`` from one lookup; ``checking`` is whether this answer is about to be rechecked. The slug is ``GITHUB_APP_SLUG`` (or the stored one), else asked from
    GitHub with the App JWT; ``rejected`` is whether GitHub no longer accepts the App.

    With credentials, GitHub is asked even when the slug is known, so a deleted App yields no install link.
    A known slug never waits for that answer: the last one is returned and a stale one is rechecked in the
    background, so sign-in pages are not held up by GitHub.
    The slug is None when the App is not configured, rejected, or its slug is unknown and GitHub can't be asked;
    never raises."""
    app_id, private_key, configured_slug = github_app_credentials.app_snapshot()
    if not app_id or not private_key:
        return configured_slug, False, False
    app = (app_id, private_key)
    if (hit := _fresh_cached_slug(app)) is not None:
        return *hit, False
    if configured_slug:
        with _lock:
            last = _slug_cache
        checking = True
        if _slug_lookup_lock.acquire(blocking=False):  # else a recheck is already running
            try:
                threading.Thread(target=_recheck_slug, args=(app, configured_slug), daemon=True).start()
            except RuntimeError:  # no thread to be had: _recheck_slug will never release the lock
                _slug_lookup_lock.release()
                checking = False
                logger.warning("could not start the GitHub App recheck", exc_info=True)
        status = (last[1], last[2]) if last is not None and last[0] == app else (configured_slug, False)
        return *status, checking
    with _slug_lookup_lock:
        # A peer may have filled (or negative-cached) the slug while this thread waited.
        if (hit := _fresh_cached_slug(app)) is not None:
            return *hit, False
        return *_look_up_slug(app, configured_slug), False


def _recheck_slug(app: tuple[str, str], configured_slug: str) -> None:
    """Background half of ``get_app_slug_status``; releases the lookup lock its caller took."""
    try:
        if _fresh_cached_slug(app) is None:
            _look_up_slug(app, configured_slug)
    finally:
        _slug_lookup_lock.release()


def _look_up_slug(app: tuple[str, str], configured_slug: str | None) -> tuple[str | None, bool]:
    """Ask GitHub about the App and cache the answer. The caller holds ``_slug_lookup_lock``."""
    global _slug_cache
    slug, rejected, answered, ttl = configured_slug, False, False, _SLUG_MISS_TTL_SECONDS
    try:
        headers = {
            "Authorization": f"Bearer {generate_app_jwt(credentials=app)}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        with httpx.Client(timeout=5) as client:
            resp = client.get(f"{settings.github_api_base}/app", headers=headers)
        resp.raise_for_status()
        body = resp.json()  # a 200 that isn't the App (a proxy or maintenance page) is no answer
        slug = configured_slug or body.get("slug") or None
        answered = True
        if slug:
            ttl = _SLUG_TTL_SECONDS
    # TypeError: an encrypted PEM (jwt loads the key without a password).
    except (httpx.HTTPError, ValueError, TypeError, jwt.PyJWTError, GitHubAppNotConfigured) as exc:
        logger.warning("could not read the GitHub App from GitHub", exc_info=True)
        if is_rejection(exc):
            slug, rejected = None, True
    with _lock:
        # An outage or rate limit says nothing about the App, so it must not undo a rejection.
        if not answered and _slug_cache is not None and _slug_cache[0] == app and _slug_cache[2]:
            slug, rejected = None, True
        _slug_cache = (app, slug, rejected, time.monotonic() + ttl)
    return slug, rejected


def mark_rejected() -> None:
    """Record a rejection another call just saw, so no install link is offered until the next recheck."""
    global _slug_cache
    app_id, private_key, _ = github_app_credentials.app_snapshot()
    if not app_id or not private_key:
        return
    with _lock:
        _slug_cache = ((app_id, private_key), None, True, time.monotonic() + _SLUG_MISS_TTL_SECONDS)


def clear_cache() -> None:
    """Drop all cached installation tokens and the cached slug (used by tests and on config change)."""
    global _slug_cache
    with _lock:
        _cache.clear()
        _cache_read_only.clear()
        _mint_locks.clear()
        _slug_cache = None
