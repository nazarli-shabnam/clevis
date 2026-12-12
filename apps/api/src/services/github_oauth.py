"""GitHub OAuth — "Sign in with GitHub" helpers: sign_state/verify_state (CSRF state,
HS256), build_authorize_url, exchange_code_for_token, fetch_identity.

`verify_state` binds the signed state to a nonce cookie set on the browser that started
the flow -- without this, a validly-signed state could be replayed from a different
browser (login-CSRF). Find-or-create of the local `users` row lives in the router.
"""

from __future__ import annotations

import hmac
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx
import jwt

from src.core.config import settings
from src.services import github_app_credentials

_OAUTH_SCOPE = "read:user user:email read:org"
_STATE_TTL_SECONDS = 600  # 10 minutes between /login and /callback
_STATE_ALG = "HS256"
_STATE_PURPOSE = "github_oauth"
# State for linking GitHub to an already signed-in account (see routers/github_auth.py). Signed with the same key
# but a different purpose, so a sign-in state can never complete a link and the other way round.
LINK_PURPOSE = "github_link"

# Cookie carrying the per-flow nonce that binds `state` to the browser that started it.
# Exported so the router can use the same name for both setting and reading the cookie.
STATE_COOKIE_NAME = "clevis_oauth_state"
STATE_COOKIE_MAX_AGE_SECONDS = _STATE_TTL_SECONDS


class GitHubOAuthNotConfigured(RuntimeError):
    """Raised when the OAuth client id/secret are not configured."""


class GitHubOAuthError(RuntimeError):
    """Raised when GitHub returns an error during the OAuth exchange."""


def _require_client() -> tuple[str, str]:
    client_id = github_app_credentials.client_id()
    client_secret = github_app_credentials.client_secret()
    if not client_id or not client_secret:
        raise GitHubOAuthNotConfigured(
            "GITHUB_APP_CLIENT_ID and GITHUB_APP_CLIENT_SECRET must be set for GitHub login"
        )
    return client_id, client_secret


def is_configured() -> bool:
    """Whether "Sign in with GitHub" can start at all (client id and secret are set)."""
    return bool(github_app_credentials.client_id() and github_app_credentials.client_secret())


def _web_base() -> str:
    """OAuth authorize/token endpoints live on the web host, not the API host."""
    base = settings.github_api_base.rstrip("/")
    if base == "https://api.github.com":
        return "https://github.com"
    if base.endswith("/api/v3"):  # GitHub Enterprise: https://host/api/v3 -> https://host
        return base[: -len("/api/v3")]
    return base


_DOT = {".", "%2e"}
_DOT_DOT = {"..", ".%2e", "%2e.", "%2e%2e"}


def _resolves_to_protocol_relative(path: str) -> bool:
    """Whether the path, once a browser resolves its dot segments, starts with "//" (e.g. "/..//evil.com")."""
    kept: list[str] = []
    for segment in path.split("?", 1)[0].split("#", 1)[0].split("/")[1:]:
        lowered = segment.lower()
        if lowered in _DOT_DOT:
            if kept:
                kept.pop()
        elif lowered not in _DOT:
            kept.append(segment)
    return ("/" + "/".join(kept)).startswith("//")


def safe_next_path(next_path: str | None) -> str | None:
    """Only accept unambiguous same-site relative paths -- mirrors safeNextPath() in
    apps/ui/app/login/page.tsx. Rejects protocol-relative ("//..."), backslash variants,
    and control characters that could let URL parsing reinterpret this as an external
    navigation target, and paths whose dot segments resolve to a protocol-relative one. Used both to validate the incoming `next` query param before it's
    embedded in the signed state, and again when reading it back out of the state at the
    callback, so a malformed claim can never end up in a redirect."""
    if not next_path or not next_path.startswith("/") or next_path.startswith("//"):
        return None
    if "\\" in next_path or any(ord(c) < 0x20 or ord(c) == 0x7F for c in next_path):
        return None
    if _resolves_to_protocol_relative(next_path):
        return None
    return next_path


def sign_state(
    *,
    now: int | None = None,
    next: str | None = None,
    link_user_id: int | None = None,
    link_token_version: int = 0,
    link_session_jti: str | None = None,
    link_session_exp: int | None = None,
) -> tuple[str, str]:
    """Returns (state, nonce). Callers must also set `nonce` as the STATE_COOKIE_NAME
    cookie value on the browser and pass it back into verify_state() as cookie_nonce.
    `next`, if a valid same-site path, is embedded in the signed payload so the callback
    can redirect back to it -- see decode_state_next(). `link_user_id` makes it a link state (purpose
    LINK_PURPOSE) bound to that user, to their `token_version` at the time (so signing out everywhere before the
    callback invalidates it) and to the session that started it (`link_session_jti`, so logging that session
    out does too, and `link_session_exp`, so the revocation row purging at that expiry cannot reopen it): see
    decode_state_link()."""
    issued = int(now if now is not None else time.time())
    nonce = secrets.token_urlsafe(24)
    payload = {
        "iat": issued,
        "exp": issued + _STATE_TTL_SECONDS,
        "purpose": _STATE_PURPOSE if link_user_id is None else LINK_PURPOSE,
        "nonce": nonce,
    }
    if link_user_id is not None:
        payload["uid"] = link_user_id
        payload["tv"] = link_token_version
        if link_session_jti:
            payload["jti"] = link_session_jti
        if link_session_exp:
            payload["sexp"] = link_session_exp
    validated_next = safe_next_path(next)
    if validated_next:
        payload["next"] = validated_next
    state = jwt.encode(payload, settings.auth_secret.get_secret_value(), algorithm=_STATE_ALG)
    return state, nonce


def verify_state(state: str, *, cookie_nonce: str | None = None, purpose: str = _STATE_PURPOSE) -> bool:
    try:
        payload = jwt.decode(state, settings.auth_secret.get_secret_value(), algorithms=[_STATE_ALG])
    except jwt.InvalidTokenError:
        return False
    if payload.get("purpose") != purpose:
        return False
    token_nonce = payload.get("nonce")
    if not token_nonce or not cookie_nonce or not hmac.compare_digest(token_nonce.encode(), cookie_nonce.encode("utf-8", "replace")):
        return False
    return True


def decode_state_link(state: str) -> tuple[int, int, str | None, int | None] | None:
    """(user id, token_version, starting session's revocation key, its expiry as epoch seconds) a link state
    was started for. Callers must call verify_state(purpose=LINK_PURPOSE) first."""
    try:
        payload = jwt.decode(state, settings.auth_secret.get_secret_value(), algorithms=[_STATE_ALG])
    except jwt.InvalidTokenError:
        return None
    uid, version = payload.get("uid"), payload.get("tv")
    if any(not isinstance(v, int) or isinstance(v, bool) for v in (uid, version)):
        return None
    jti = payload.get("jti")
    sexp = payload.get("sexp")
    return (
        uid,
        version,
        jti if isinstance(jti, str) else None,
        sexp if isinstance(sexp, int) and not isinstance(sexp, bool) else None,
    )


def decode_state_next(state: str) -> str | None:
    """Extract the `next` redirect path embedded by sign_state(), if any. Callers must call
    verify_state() first -- this does not repeat the CSRF nonce/cookie check, only re-validates
    the path shape as defense in depth."""
    try:
        payload = jwt.decode(state, settings.auth_secret.get_secret_value(), algorithms=[_STATE_ALG])
    except jwt.InvalidTokenError:
        return None
    return safe_next_path(payload.get("next"))


def build_authorize_url(*, state: str, redirect_uri: str) -> str:
    client_id, _ = _require_client()
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": _OAUTH_SCOPE,
        "state": state,
        "allow_signup": "false",
    }
    return f"{_web_base()}/login/oauth/authorize?{urlencode(params)}"


def exchange_code_for_token(code: str, *, redirect_uri: str) -> str:
    """Swap the callback `code` for a GitHub user access token."""
    client_id, client_secret = _require_client()
    url = f"{_web_base()}/login/oauth/access_token"
    try:
        with httpx.Client(timeout=20) as client:
            resp = client.post(
                url,
                headers={"Accept": "application/json"},
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                },
            )
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise GitHubOAuthError(f"GitHub token exchange failed: {exc.__class__.__name__}") from exc
    token = data.get("access_token") if isinstance(data, dict) else None
    if not token:
        raise GitHubOAuthError((data.get("error_description") if isinstance(data, dict) else None) or "No access_token in GitHub response")
    return token


@dataclass
class GitHubIdentity:
    github_user_id: int
    login: str
    name: str | None
    email: str
    avatar_url: str | None


def fetch_identity(user_token: str) -> GitHubIdentity:
    """Read the authenticated GitHub user's profile + a verified email."""
    api = settings.github_api_base.rstrip("/")
    headers = {
        "Authorization": f"Bearer {user_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        with httpx.Client(timeout=20) as client:
            u = client.get(f"{api}/user", headers=headers)
            u.raise_for_status()
            user = u.json()
            if not isinstance(user, dict) or "id" not in user or "login" not in user:
                raise GitHubOAuthError("GitHub profile is missing id or login")
            # Always read /user/emails: the profile's public email carries no verified flag, and the address
            # is what links the GitHub sign-in to an existing Clevis account.
            e = client.get(f"{api}/user/emails", headers=headers)
            if e.status_code in (403, 404):
                # The App was registered without the "Email addresses: read" account permission. The server log
                # carries the cause (the UI only shows a generic sign-in failure).
                raise GitHubOAuthError(
                    f"GitHub refused GET /user/emails (HTTP {e.status_code}): grant the GitHub App the "
                    "'Email addresses: read' account permission (GitHub App settings > Permissions & events > "
                    "Account permissions), then sign in again"
                )
            e.raise_for_status()
            emails = e.json()
            email = _primary_verified_email(emails, preferred=user.get("email")) if isinstance(emails, list) else None
    except (httpx.HTTPError, ValueError) as exc:
        raise GitHubOAuthError(f"GitHub profile lookup failed: {exc.__class__.__name__}") from exc
    if not email:
        raise GitHubOAuthError("No verified email available from GitHub")
    return GitHubIdentity(
        github_user_id=user["id"],
        login=user["login"],
        name=user.get("name"),
        email=email,
        avatar_url=user.get("avatar_url"),
    )


@dataclass
class GitHubOrgMembership:
    github_org_id: int
    login: str
    role: str  # "admin" | "member"


def list_user_org_memberships(user_token: str) -> list[GitHubOrgMembership]:
    """List the authenticated user's active org memberships, role included (needs read:org
    scope). One endpoint replaces the old list-orgs-then-check-each-role N+1 pattern —
    GET /user/memberships/orgs returns the caller's role per org in a single (paginated)
    call. Follows the Link header so callers in >100 orgs still get the full list.
    """
    api = settings.github_api_base.rstrip("/")
    headers = {
        "Authorization": f"Bearer {user_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    memberships: list[GitHubOrgMembership] = []
    url = f"{api}/user/memberships/orgs?state=active&per_page=100"
    with httpx.Client(timeout=20) as client:
        while url:
            resp = client.get(url, headers=headers)
            resp.raise_for_status()
            for m in resp.json():
                org = m["organization"]
                memberships.append(GitHubOrgMembership(github_org_id=org["id"], login=org["login"], role=m["role"]))
            url = resp.links.get("next", {}).get("url")
    return memberships


def _primary_verified_email(emails: list[dict], preferred: object = None) -> str | None:
    emails = [e for e in emails if isinstance(e, dict)]
    if isinstance(preferred, str) and preferred:
        # The profile's public email, but only if GitHub lists it as verified.
        for entry in emails:
            address = entry.get("email")
            if entry.get("verified") and isinstance(address, str) and address.lower() == preferred.lower():
                return address
    for entry in emails:
        if entry.get("primary") and entry.get("verified"):
            return entry.get("email")
    for entry in emails:  # fall back to any verified address
        if entry.get("verified"):
            return entry.get("email")
    return None
