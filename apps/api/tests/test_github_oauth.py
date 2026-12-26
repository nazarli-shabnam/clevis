"""Unit tests for the GitHub OAuth helpers (no DB, httpx mocked)."""

import time
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from pydantic import SecretStr

from src.core.config import settings
from src.services import github_oauth

_CLIENT_ID = "Iv1.abc123"
_REDIRECT = "https://api.example.com/auth/github/callback"


@pytest.fixture
def oauth_configured(monkeypatch):
    monkeypatch.setattr(settings, "github_app_client_id", _CLIENT_ID)
    monkeypatch.setattr(settings, "github_app_client_secret", SecretStr("shh-secret"))
    yield


def test_state_roundtrip():
    state, nonce = github_oauth.sign_state()
    assert github_oauth.verify_state(state, cookie_nonce=nonce) is True


def test_state_rejects_tampered_and_expired():
    assert github_oauth.verify_state("not-a-token", cookie_nonce="whatever") is False
    # exp in the past -> invalid
    expired, nonce = github_oauth.sign_state(now=1_000_000)
    assert github_oauth.verify_state(expired, cookie_nonce=nonce) is False


def test_state_rejects_wrong_purpose():
    # A token signed with our own secret but for a different purpose (or forged with a
    # mismatched purpose claim) must not validate as an OAuth state.
    now = int(time.time())
    other_purpose_token = jwt.encode(
        {"iat": now, "exp": now + 600, "purpose": "not-github-oauth", "nonce": "n"},
        settings.auth_secret.get_secret_value(),
        algorithm="HS256",
    )
    assert github_oauth.verify_state(other_purpose_token, cookie_nonce="n") is False


def test_state_rejects_missing_or_mismatched_cookie_nonce():
    # Login-CSRF: a valid state must still be rejected without the browser's own nonce cookie.
    state, nonce = github_oauth.sign_state()
    assert github_oauth.verify_state(state, cookie_nonce=None) is False
    assert github_oauth.verify_state(state, cookie_nonce="some-other-nonce") is False
    # A state minted for a different flow (different nonce) must not validate either.
    other_state, _ = github_oauth.sign_state()
    assert github_oauth.verify_state(other_state, cookie_nonce=nonce) is False
    # A non-ASCII cookie value is just a mismatch (compare_digest raises TypeError on non-ASCII str).
    assert github_oauth.verify_state(state, cookie_nonce="\xe9bc") is False


def test_build_authorize_url(oauth_configured):
    url = github_oauth.build_authorize_url(state="st", redirect_uri=_REDIRECT)
    parsed = urlparse(url)
    assert parsed.scheme == "https"
    assert parsed.netloc == "github.com"
    assert parsed.path == "/login/oauth/authorize"
    qs = parse_qs(parsed.query)
    assert qs["client_id"] == [_CLIENT_ID]
    assert qs["redirect_uri"] == [_REDIRECT]
    assert qs["scope"] == ["read:user user:email read:org"]
    assert qs["state"] == ["st"]


def test_web_base_enterprise(monkeypatch):
    monkeypatch.setattr(settings, "github_api_base", "https://ghe.acme.com/api/v3")
    assert github_oauth._web_base() == "https://ghe.acme.com"


def test_web_base_enterprise_cloud_with_data_residency(monkeypatch):
    # Data residency: API on api.<sub>.ghe.com, people use <sub>.ghe.com (the OAuth authorize/token host).
    monkeypatch.setattr(settings, "github_api_base", "https://api.octocorp.ghe.com")
    assert github_oauth._web_base() == "https://octocorp.ghe.com"


def test_exchange_code_success(oauth_configured):
    with patch("src.services.github_oauth.httpx.Client") as mock_cls:
        client = MagicMock()
        client.__enter__ = MagicMock(return_value=client)
        client.__exit__ = MagicMock(return_value=False)
        client.post = MagicMock(return_value=MagicMock(json=MagicMock(return_value={"access_token": "gho_x"})))
        mock_cls.return_value = client
        token = github_oauth.exchange_code_for_token("code123", redirect_uri=_REDIRECT)
    assert token == "gho_x"


def test_exchange_code_error_raises(oauth_configured):
    with patch("src.services.github_oauth.httpx.Client") as mock_cls:
        client = MagicMock()
        client.__enter__ = MagicMock(return_value=client)
        client.__exit__ = MagicMock(return_value=False)
        client.post = MagicMock(
            return_value=MagicMock(json=MagicMock(return_value={"error": "bad_verification_code", "error_description": "nope"}))
        )
        mock_cls.return_value = client
        with pytest.raises(github_oauth.GitHubOAuthError):
            github_oauth.exchange_code_for_token("bad", redirect_uri=_REDIRECT)


def _client_raising(method: str, exc: Exception):
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    setattr(client, method, MagicMock(side_effect=exc))
    return client


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("slow"), httpx.ConnectError("down"), ValueError("not json")])
def test_exchange_code_transport_and_parse_errors_become_oauth_errors(oauth_configured, exc):
    with patch("src.services.github_oauth.httpx.Client", return_value=_client_raising("post", exc)):
        with pytest.raises(github_oauth.GitHubOAuthError):
            github_oauth.exchange_code_for_token("code", redirect_uri=_REDIRECT)


def test_exchange_code_5xx_becomes_an_oauth_error(oauth_configured):
    resp = httpx.Response(500, request=httpx.Request("POST", "https://github.com/login/oauth/access_token"))
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.post = MagicMock(return_value=resp)
    with patch("src.services.github_oauth.httpx.Client", return_value=client):
        with pytest.raises(github_oauth.GitHubOAuthError):
            github_oauth.exchange_code_for_token("code", redirect_uri=_REDIRECT)


@pytest.mark.parametrize("profile", [{"login": "gh", "email": "a@b.c"}, {"id": 1, "email": "a@b.c"}, ["not", "a", "dict"]])
def test_fetch_identity_profile_without_id_or_login_is_an_oauth_error(profile):
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.get = MagicMock(return_value=MagicMock(json=MagicMock(return_value=profile)))
    with patch("src.services.github_oauth.httpx.Client", return_value=client):
        with pytest.raises(github_oauth.GitHubOAuthError):
            github_oauth.fetch_identity("gho_x")


@pytest.mark.parametrize("emails", [{"message": "nope"}, ["junk", 3]])
def test_fetch_identity_malformed_emails_response_is_an_oauth_error_not_a_crash(emails):
    profile = MagicMock(json=MagicMock(return_value={"id": 1, "login": "gh", "email": None}))
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.get = MagicMock(side_effect=[profile, MagicMock(json=MagicMock(return_value=emails))])
    with patch("src.services.github_oauth.httpx.Client", return_value=client):
        with pytest.raises(github_oauth.GitHubOAuthError):
            github_oauth.fetch_identity("gho_x")


def test_fetch_identity_timeout_becomes_an_oauth_error():
    with patch("src.services.github_oauth.httpx.Client", return_value=_client_raising("get", httpx.ReadTimeout("slow"))):
        with pytest.raises(github_oauth.GitHubOAuthError):
            github_oauth.fetch_identity("gho_x")


def _identity_client(profile: dict, emails: list):
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.get = MagicMock(
        side_effect=[MagicMock(json=MagicMock(return_value=profile)), MagicMock(json=MagicMock(return_value=emails))]
    )
    return client


def test_fetch_identity_uses_profile_email_when_github_lists_it_as_verified():
    profile = {"id": 42, "login": "octocat", "name": "Octo", "email": "Octo@example.com", "avatar_url": "http://a/x.png"}
    emails = [
        {"email": "main@example.com", "primary": True, "verified": True},
        {"email": "octo@example.com", "primary": False, "verified": True},
    ]
    client = _identity_client(profile, emails)
    with patch("src.services.github_oauth.httpx.Client", return_value=client):
        ident = github_oauth.fetch_identity("gho_x")
    assert ident.github_user_id == 42
    assert ident.login == "octocat"
    assert ident.email == "octo@example.com"
    assert client.get.call_args_list[1].args[0].endswith("/user/emails")


def test_fetch_identity_ignores_an_unverified_profile_email():
    # The public profile email has no verified flag of its own; taking it as is would let an account claim an
    # address it doesn't own and be linked to the Clevis account that does.
    profile = {"id": 42, "login": "octocat", "name": None, "email": "victim@example.com", "avatar_url": None}
    emails = [
        {"email": "victim@example.com", "primary": False, "verified": False},
        {"email": "mine@example.com", "primary": True, "verified": True},
    ]
    with patch("src.services.github_oauth.httpx.Client", return_value=_identity_client(profile, emails)):
        ident = github_oauth.fetch_identity("gho_x")
    assert ident.email == "mine@example.com"


def test_fetch_identity_with_only_an_unverified_profile_email_is_an_oauth_error():
    profile = {"id": 42, "login": "octocat", "name": None, "email": "victim@example.com", "avatar_url": None}
    emails = [{"email": "victim@example.com", "primary": True, "verified": False}]
    with patch("src.services.github_oauth.httpx.Client", return_value=_identity_client(profile, emails)):
        with pytest.raises(github_oauth.GitHubOAuthError):
            github_oauth.fetch_identity("gho_x")


def test_fetch_identity_falls_back_to_emails_endpoint():
    profile = MagicMock(json=MagicMock(return_value={"id": 7, "login": "no-email", "name": None, "email": None, "avatar_url": None}))
    emails = MagicMock(
        json=MagicMock(
            return_value=[
                {"email": "secondary@example.com", "primary": False, "verified": True},
                {"email": "main@example.com", "primary": True, "verified": True},
            ]
        )
    )
    with patch("src.services.github_oauth.httpx.Client") as mock_cls:
        client = MagicMock()
        client.__enter__ = MagicMock(return_value=client)
        client.__exit__ = MagicMock(return_value=False)
        client.get = MagicMock(side_effect=[profile, emails])
        mock_cls.return_value = client
        ident = github_oauth.fetch_identity("gho_x")
    assert ident.email == "main@example.com"
    assert client.get.call_count == 2


def test_list_user_org_memberships_follows_pagination():
    page1 = MagicMock(
        links={"next": {"url": "https://api.github.com/user/memberships/orgs?page=2"}},
        json=MagicMock(
            return_value=[
                {"role": "admin", "organization": {"id": 1, "login": "acme"}},
            ]
        ),
    )
    page2 = MagicMock(
        links={},
        json=MagicMock(
            return_value=[
                {"role": "member", "organization": {"id": 2, "login": "other-org"}},
            ]
        ),
    )
    with patch("src.services.github_oauth.httpx.Client") as mock_cls:
        client = MagicMock()
        client.__enter__ = MagicMock(return_value=client)
        client.__exit__ = MagicMock(return_value=False)
        client.get = MagicMock(side_effect=[page1, page2])
        mock_cls.return_value = client
        memberships = github_oauth.list_user_org_memberships("gho_x")
    assert client.get.call_count == 2
    assert [(m.login, m.role) for m in memberships] == [("acme", "admin"), ("other-org", "member")]


def test_safe_next_path_accepts_relative_paths():
    assert github_oauth.safe_next_path("/invite/abc123") == "/invite/abc123"
    assert github_oauth.safe_next_path("/") == "/"


def test_safe_next_path_rejects_unsafe_values():
    assert github_oauth.safe_next_path(None) is None
    assert github_oauth.safe_next_path("") is None
    assert github_oauth.safe_next_path("relative") is None
    assert github_oauth.safe_next_path("//evil.com") is None
    assert github_oauth.safe_next_path("/\\evil.com") is None
    assert github_oauth.safe_next_path("/x\x00y") is None


def test_safe_next_path_rejects_dot_segments_that_resolve_to_a_protocol_relative_path():
    for unsafe in ("/..//evil.com", "/.//evil.com", "/%2e%2e//evil.com", "/a/../..//evil.com", "/.%2e//evil.com"):
        assert github_oauth.safe_next_path(unsafe) is None, unsafe


def test_safe_next_path_keeps_ordinary_paths_with_dots_and_double_slashes_after_the_start():
    for ok in ("/invite/a.b", "/a/../b", "/a//b", "/x?next=//y", "/.well-known/x", "/a/./b#//z"):
        assert github_oauth.safe_next_path(ok) == ok, ok


def test_sign_state_embeds_valid_next():
    state, nonce = github_oauth.sign_state(next="/invite/abc123")
    assert github_oauth.verify_state(state, cookie_nonce=nonce) is True
    assert github_oauth.decode_state_next(state) == "/invite/abc123"


def test_sign_state_drops_unsafe_next():
    state, nonce = github_oauth.sign_state(next="//evil.com")
    assert github_oauth.verify_state(state, cookie_nonce=nonce) is True
    assert github_oauth.decode_state_next(state) is None


def test_sign_state_without_next_has_no_next_claim():
    state, nonce = github_oauth.sign_state()
    assert github_oauth.verify_state(state, cookie_nonce=nonce) is True
    assert github_oauth.decode_state_next(state) is None


def test_decode_state_next_rejects_garbage():
    assert github_oauth.decode_state_next("not-a-token") is None


def test_not_configured_raises(monkeypatch):
    # Force unconfigured regardless of the ambient .env (a real App may be configured locally).
    monkeypatch.setattr(settings, "github_app_client_id", None)
    monkeypatch.setattr(settings, "github_app_client_secret", None)
    with pytest.raises(github_oauth.GitHubOAuthNotConfigured):
        github_oauth.build_authorize_url(state="s", redirect_uri=_REDIRECT)


@pytest.mark.parametrize("status_code", [403, 404])
def test_fetch_identity_names_the_missing_email_permission_when_github_refuses_user_emails(status_code):
    client = _identity_client({"id": 1, "login": "octocat", "email": "o@example.com"}, [])
    client.get.side_effect = [
        MagicMock(json=MagicMock(return_value={"id": 1, "login": "octocat", "email": "o@example.com"})),
        MagicMock(status_code=status_code),
    ]
    with patch("src.services.github_oauth.httpx.Client", return_value=client):
        with pytest.raises(github_oauth.GitHubOAuthError, match="Email addresses: read"):
            github_oauth.fetch_identity("gho_x")
