"""Unit tests for the GitHub App installation-token service (no DB, httpx mocked)."""

import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from src.core.config import Settings, settings
from src.services import github_app

_APP_ID = "123456"


def _make_keypair() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public_pem = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return private_pem, public_pem


@pytest.fixture
def app_configured(monkeypatch):
    """Configure the GitHub App settings with a throwaway keypair; clear the token cache."""
    private_pem, public_pem = _make_keypair()
    monkeypatch.setattr(settings, "github_app_id", _APP_ID)
    monkeypatch.setattr(settings, "github_app_private_key", SecretStr(private_pem))
    github_app.clear_cache()
    yield public_pem
    github_app.clear_cache()


def test_generate_app_jwt_claims_and_signature(app_configured):
    public_pem = app_configured
    token = github_app.generate_app_jwt(now=1_000_000)

    decoded = jwt.decode(token, public_pem, algorithms=["RS256"], options={"verify_exp": False})
    assert decoded["iss"] == _APP_ID
    assert decoded["iat"] == 1_000_000 - github_app._APP_JWT_BACKDATE_SECONDS
    assert decoded["exp"] == 1_000_000 + github_app._APP_JWT_TTL_SECONDS


def test_get_installation_token_caches(app_configured):
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_resp = MagicMock()
        mock_resp.json = MagicMock(return_value={"token": "ghs_abc", "expires_at": future})
        mock_client.post = MagicMock(return_value=mock_resp)
        mock_cls.return_value = mock_client

        first = github_app.get_installation_token(99)
        second = github_app.get_installation_token(99)

    assert first == second == "ghs_abc"
    # Second call must be served from cache — only one HTTP request total.
    mock_client.post.assert_called_once()
    # Token request hits the installation access-tokens endpoint.
    url = mock_client.post.call_args.args[0]
    assert url.endswith("/app/installations/99/access_tokens")


def test_expired_cache_refetches(app_configured):
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        resp_expired = MagicMock(json=MagicMock(return_value={"token": "ghs_old", "expires_at": past}))
        resp_fresh = MagicMock(json=MagicMock(return_value={"token": "ghs_new", "expires_at": future}))
        mock_client.post = MagicMock(side_effect=[resp_expired, resp_fresh])
        mock_cls.return_value = mock_client

        first = github_app.get_installation_token(7)   # already-expired token, not cached
        second = github_app.get_installation_token(7)   # must refetch

    assert first == "ghs_old"
    assert second == "ghs_new"
    assert mock_client.post.call_count == 2


def test_get_installation_token_rechecks_cache_after_acquiring_mint_lock(app_configured, monkeypatch):
    # Simulates another thread minting the token in the window between the lock-free
    # cache check and this call acquiring the per-installation mint lock: the second
    # check must short-circuit and no HTTP mint should happen.
    calls: list[int] = []

    def fake_cached(installation_id: int, min_ttl_seconds: int = 60):
        calls.append(installation_id)
        return None if len(calls) == 1 else "ghs_raced"

    minted = MagicMock()
    monkeypatch.setattr(github_app, "_cached_token", fake_cached)
    monkeypatch.setattr(github_app, "_request_installation_token", minted)

    assert github_app.get_installation_token(42) == "ghs_raced"
    minted.assert_not_called()


def test_not_configured_raises(monkeypatch):
    monkeypatch.setattr(settings, "github_app_id", None)
    monkeypatch.setattr(settings, "github_app_private_key", None)
    with pytest.raises(github_app.GitHubAppNotConfigured):
        github_app.generate_app_jwt()


def test_get_installation_uses_app_jwt_not_installation_token(app_configured):
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_resp = MagicMock()
        mock_resp.json = MagicMock(return_value={"id": 99, "account": {"login": "acme", "type": "Organization"}})
        mock_client.get = MagicMock(return_value=mock_resp)
        mock_cls.return_value = mock_client

        result = github_app.get_installation(99)

    assert result["account"]["login"] == "acme"
    url = mock_client.get.call_args.args[0]
    assert url.endswith("/app/installations/99")
    auth_header = mock_client.get.call_args.kwargs["headers"]["Authorization"]
    # Distinct from an installation access token (which get_installation_token would mint) —
    # this must be the App's own JWT, decodable with the App's public key.
    token = auth_header.removeprefix("Bearer ")
    decoded = jwt.decode(token, app_configured, algorithms=["RS256"], options={"verify_exp": False})
    assert decoded["iss"] == _APP_ID


def test_get_app_uses_the_app_jwt(app_configured):
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        client = MagicMock()
        client.__enter__ = MagicMock(return_value=client)
        client.__exit__ = MagicMock(return_value=False)
        client.get = MagicMock(return_value=MagicMock(json=MagicMock(return_value={"slug": "clevis"})))
        mock_cls.return_value = client
        assert github_app.get_app() == {"slug": "clevis"}
    assert client.get.call_args.args[0].endswith("/app")
    token = client.get.call_args.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
    assert jwt.decode(token, app_configured, algorithms=["RS256"], options={"verify_exp": False})["iss"] == _APP_ID


def test_get_installation_raises_on_404(app_configured):
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError(
                "not found",
                request=httpx.Request("GET", "https://api.github.com/app/installations/404"),
                response=httpx.Response(404),
            )
        )
        mock_client.get = MagicMock(return_value=mock_resp)
        mock_cls.return_value = mock_client

        with pytest.raises(httpx.HTTPStatusError):
            github_app.get_installation(404)


def _mock_get_client(mock_resp):
    mock_client = MagicMock()
    mock_client.__enter__ = MagicMock(return_value=mock_client)
    mock_client.__exit__ = MagicMock(return_value=False)
    mock_client.get = MagicMock(return_value=mock_resp)
    return mock_client


def _mock_delete_client(mock_resp: MagicMock) -> MagicMock:
    mock_client = MagicMock()
    mock_client.__enter__ = MagicMock(return_value=mock_client)
    mock_client.__exit__ = MagicMock(return_value=False)
    mock_client.delete = MagicMock(return_value=mock_resp)
    return mock_client


def test_delete_installation_calls_the_uninstall_endpoint(app_configured):
    mock_resp = MagicMock(status_code=204)
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_delete_client(mock_resp)
        github_app.delete_installation(42)

    mock_resp.raise_for_status.assert_called_once()
    url = mock_cls.return_value.delete.call_args.args[0]
    assert url.endswith("/app/installations/42")
    headers = mock_cls.return_value.delete.call_args.kwargs["headers"]
    assert headers["Authorization"].startswith("Bearer ")


def test_delete_installation_treats_404_as_success(app_configured):
    """Already uninstalled on GitHub's side (e.g. the user beat us to it) -- same end
    state as a successful delete, not an error."""
    mock_resp = MagicMock(status_code=404)
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_delete_client(mock_resp)
        github_app.delete_installation(42)  # must not raise

    mock_resp.raise_for_status.assert_not_called()


def test_delete_installation_propagates_other_http_errors(app_configured):
    mock_resp = MagicMock(status_code=500)
    mock_resp.raise_for_status = MagicMock(
        side_effect=httpx.HTTPStatusError(
            "server error",
            request=httpx.Request("DELETE", "https://api.github.com/app/installations/42"),
            response=httpx.Response(500),
        )
    )
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_delete_client(mock_resp)
        with pytest.raises(httpx.HTTPStatusError):
            github_app.delete_installation(42)


def test_get_user_login_by_id_returns_the_current_login():
    mock_resp = MagicMock(status_code=200)
    mock_resp.json = MagicMock(return_value={"id": 111, "login": "alice-new"})
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_get_client(mock_resp)
        login = github_app.get_user_login_by_id("itok", 111)

    assert login == "alice-new"
    assert mock_cls.return_value.get.call_args.args[0].endswith("/user/111")
    assert mock_cls.return_value.get.call_args.kwargs["headers"]["Authorization"] == "Bearer itok"


def test_get_user_login_by_id_returns_none_for_an_unknown_id():
    mock_resp = MagicMock(status_code=404)
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_get_client(mock_resp)
        assert github_app.get_user_login_by_id("itok", 111) is None
    mock_resp.raise_for_status.assert_not_called()


def test_get_org_membership_role_returns_role_for_active_membership():
    mock_resp = MagicMock(status_code=200)
    mock_resp.json = MagicMock(return_value={"state": "active", "role": "admin"})
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_get_client(mock_resp)
        role = github_app.get_org_membership_role("itok", "acme", "founder")

    assert role == "admin"
    mock_resp.raise_for_status.assert_called_once()
    url = mock_cls.return_value.get.call_args.args[0]
    assert url.endswith("/orgs/acme/memberships/founder")
    headers = mock_cls.return_value.get.call_args.kwargs["headers"]
    assert headers["Authorization"] == "Bearer itok"


def test_get_org_membership_role_returns_none_on_404():
    mock_resp = MagicMock(status_code=404)
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_get_client(mock_resp)
        role = github_app.get_org_membership_role("itok", "acme", "outsider")

    assert role is None
    mock_resp.raise_for_status.assert_not_called()


def test_get_org_membership_role_returns_none_for_pending_invite():
    mock_resp = MagicMock(status_code=200)
    mock_resp.json = MagicMock(return_value={"state": "pending", "role": "admin"})
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_get_client(mock_resp)
        role = github_app.get_org_membership_role("itok", "acme", "invitee")

    assert role is None


def test_get_org_membership_role_propagates_other_http_errors():
    mock_resp = MagicMock(status_code=500)
    mock_resp.raise_for_status = MagicMock(
        side_effect=httpx.HTTPStatusError(
            "server error",
            request=httpx.Request("GET", "https://api.github.com/orgs/acme/memberships/founder"),
            response=httpx.Response(500),
        )
    )
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_get_client(mock_resp)
        with pytest.raises(httpx.HTTPStatusError):
            github_app.get_org_membership_role("itok", "acme", "founder")


# ── get_app_slug_state ──────────────────────────────────────────────────────────────

def _slug_response(slug):
    resp = MagicMock()
    resp.json = MagicMock(return_value={"slug": slug})
    return resp


def _rechecked_slug_status():
    """The status once the background recheck of a configured slug has finished."""
    github_app.get_app_slug_state()[:2]
    with github_app._slug_lookup_lock:  # held until the recheck is done
        pass
    return github_app.get_app_slug_state()[:2]


def test_app_slug_setting_wins_over_githubs_answer(app_configured, monkeypatch):
    monkeypatch.setattr(settings, "github_app_slug", "from-env")
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_get_client(_slug_response("other"))
        assert _rechecked_slug_status() == ("from-env", False)


@pytest.mark.parametrize(
    "status,slug,rejected",
    [(401, None, True), (404, None, True), (403, "from-env", False), (500, "from-env", False)],
)
def test_configured_slug_is_dropped_only_when_github_rejects_the_app(app_configured, monkeypatch, status, slug, rejected):
    monkeypatch.setattr(settings, "github_app_slug", "from-env")
    resp = httpx.Response(status, request=httpx.Request("GET", "https://api.github.com/app"))
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_get_client(resp)
        assert _rechecked_slug_status() == (slug, rejected)


def test_a_configured_slug_is_answered_without_waiting_for_github(app_configured, monkeypatch):
    monkeypatch.setattr(settings, "github_app_slug", "from-env")
    release = threading.Event()
    rejection = httpx.Response(404, request=httpx.Request("GET", "https://api.github.com/app"))

    def slow(*_args, **_kwargs):
        release.wait(10)
        return rejection

    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_client = _mock_get_client(rejection)
        mock_client.get.side_effect = slow
        mock_cls.return_value = mock_client
        assert github_app.get_app_slug_state()[:2] == ("from-env", False)
        assert github_app.get_app_slug_state()[:2] == ("from-env", False)
        release.set()
        assert _rechecked_slug_status() == (None, True)
    assert mock_client.get.call_count == 1


@pytest.mark.parametrize("status,body", [(500, b""), (200, b"<html>maintenance</html>")])
def test_an_outage_does_not_bring_back_a_rejected_app(app_configured, monkeypatch, status, body):
    monkeypatch.setattr(settings, "github_app_slug", "from-env")
    request = httpx.Request("GET", "https://api.github.com/app")
    answers = [httpx.Response(404, request=request), httpx.Response(status, request=request, content=body)]
    client = _mock_get_client(MagicMock())
    client.get.side_effect = answers
    with patch.object(github_app.httpx, "Client", return_value=client):
        github_app.get_app_slug_state()[:2]
        assert _rechecked_slug_status() == (None, True)
        with github_app._lock:  # expire the rejection so GitHub is asked again
            github_app._slug_cache = (*github_app._slug_cache[:3], 0.0)
        github_app.get_app_slug_state()[:2]
        assert _rechecked_slug_status() == (None, True)


def test_a_rejection_seen_elsewhere_drops_the_cached_install_slug(app_configured, monkeypatch):
    monkeypatch.setattr(settings, "github_app_slug", "from-env")
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_get_client(_slug_response("from-github"))
        assert _rechecked_slug_status() == ("from-env", False)
    github_app.mark_rejected()
    assert github_app.get_app_slug_state()[:2] == (None, True)


def test_a_recheck_thread_that_cannot_start_releases_the_lock(app_configured, monkeypatch):
    monkeypatch.setattr(settings, "github_app_slug", "from-env")
    with patch.object(github_app.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
        assert github_app.get_app_slug_state()[:2] == ("from-env", False)
    assert not github_app._slug_lookup_lock.locked()


def test_a_stale_answer_says_it_is_being_rechecked(app_configured, monkeypatch):
    monkeypatch.setattr(settings, "github_app_slug", "from-env")
    # The recheck finishing before the caller reads the answer must not clear the flag.
    with patch.object(github_app.threading.Thread, "start", lambda self: github_app._slug_lookup_lock.release()):
        assert github_app.get_app_slug_state() == ("from-env", False, True)


def test_cached_slug_status_is_not_reused_for_other_credentials(app_configured, monkeypatch):
    monkeypatch.setattr(settings, "github_app_slug", None)
    gone = httpx.Response(404, request=httpx.Request("GET", "https://api.github.com/app"))
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_get_client(gone)
        assert github_app.get_app_slug_state()[:2] == (None, True)
        # Replaced without clear_cache(), as when another process confirmed the new App.
        monkeypatch.setattr(settings, "github_app_id", "999999")
        mock_cls.return_value = _mock_get_client(_slug_response("new-app"))
        assert github_app.get_app_slug_state()[:2] == ("new-app", False)
        # No readable credentials: nothing to report as rejected.
        monkeypatch.setattr(settings, "github_app_id", None)
        assert github_app.get_app_slug_state()[:2] == (None, False)


def test_app_slug_uses_one_credential_snapshot(app_configured, monkeypatch):
    # An App replaced right after the snapshot must not lend its key to the old App's slug.
    snapshot = github_app.github_app_credentials.app_snapshot

    def replaced_after_snapshot():
        old = snapshot()
        monkeypatch.setattr(settings, "github_app_id", "999999")
        return old

    monkeypatch.setattr(github_app.github_app_credentials, "app_snapshot", replaced_after_snapshot)
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_client = _mock_get_client(_slug_response("old-app"))
        mock_cls.return_value = mock_client
        assert github_app.get_app_slug_state()[0] == "old-app"
    token = mock_client.get.call_args.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
    assert jwt.decode(token, app_configured, algorithms=["RS256"], options={"verify_exp": False})["iss"] == _APP_ID


def test_app_slug_is_read_from_github_with_the_app_jwt_and_cached(app_configured, monkeypatch):
    monkeypatch.setattr(settings, "github_app_slug", None)
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_client = _mock_get_client(_slug_response("clevis-app"))
        mock_cls.return_value = mock_client
        assert github_app.get_app_slug_state()[0] == "clevis-app"
        assert github_app.get_app_slug_state()[0] == "clevis-app"
    assert mock_client.get.call_count == 1
    assert mock_client.get.call_args.args[0].endswith("/app")
    token = mock_client.get.call_args.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
    assert jwt.decode(token, app_configured, algorithms=["RS256"], options={"verify_exp": False})["iss"] == _APP_ID


def test_app_slug_is_none_when_app_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "github_app_slug", None)
    monkeypatch.setattr(settings, "github_app_id", None)
    github_app.clear_cache()
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        assert github_app.get_app_slug_state()[0] is None
    mock_cls.assert_not_called()


def test_app_slug_failure_is_none_and_briefly_cached(app_configured, monkeypatch):
    monkeypatch.setattr(settings, "github_app_slug", None)
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.get = MagicMock(side_effect=httpx.ConnectError("down"))
        mock_cls.return_value = mock_client
        assert github_app.get_app_slug_state()[0] is None
        assert github_app.get_app_slug_state()[0] is None
    assert mock_client.get.call_count == 1

def test_app_slug_encrypted_key_typeerror_is_none_and_cached(app_configured, monkeypatch):
    monkeypatch.setattr(settings, "github_app_slug", None)
    calls = []

    def boom(**_):
        calls.append(1)
        raise TypeError("Password was not given but private key is encrypted")

    monkeypatch.setattr(github_app, "generate_app_jwt", boom)
    assert github_app.get_app_slug_state()[0] is None
    assert github_app.get_app_slug_state()[0] is None
    assert len(calls) == 1


def test_concurrent_slug_misses_share_one_lookup(app_configured, monkeypatch):
    import threading
    import time as _time

    monkeypatch.setattr(settings, "github_app_slug", None)
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_client = _mock_get_client(_slug_response("clevis-app"))
        mock_client.get.side_effect = lambda *a, **k: (_time.sleep(0.2), _slug_response("clevis-app"))[1]
        mock_cls.return_value = mock_client
        results = []
        threads = [threading.Thread(target=lambda: results.append(github_app.get_app_slug_state()[0])) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert results == ["clevis-app"] * 5
    assert mock_client.get.call_count == 1


# --- private-key format (issue #1032) ---

def _settings_with_key(key: str) -> Settings:
    return Settings(
        _env_file=None,
        database_url="postgresql+psycopg://u:p@localhost/db",
        job_secret_key="k",
        auth_secret="x" * 32,
        redis_url="redis://localhost",
        github_app_private_key=key,
    )


def test_single_line_key_with_literal_backslash_n_is_restored_and_signs(monkeypatch):
    private_pem, public_pem = _make_keypair()
    one_line = private_pem.strip().replace("\n", "\\n")
    assert "\n" not in one_line

    key = _settings_with_key(one_line).github_app_private_key
    assert key.get_secret_value() == private_pem.strip()

    monkeypatch.setattr(settings, "github_app_id", _APP_ID)
    monkeypatch.setattr(settings, "github_app_private_key", key)
    decoded = jwt.decode(github_app.generate_app_jwt(), public_pem, algorithms=["RS256"], options={"verify_exp": False})
    assert decoded["iss"] == _APP_ID


def test_multiline_key_is_left_unchanged():
    private_pem, _ = _make_keypair()
    assert _settings_with_key(private_pem).github_app_private_key.get_secret_value() == private_pem.strip()


def test_warns_at_startup_for_an_invalid_key(monkeypatch, caplog):
    monkeypatch.setattr(settings, "github_app_private_key", SecretStr("-----BEGIN RSA PRIVATE KEY-----\nnot-a-key"))
    with caplog.at_level("ERROR", logger="src.services.github_app"):
        github_app.warn_if_private_key_invalid()
    assert "GITHUB_APP_PRIVATE_KEY is set but is not a valid PEM private key" in caplog.text


def test_no_warning_for_a_valid_or_unset_key(app_configured, monkeypatch, caplog):
    with caplog.at_level("ERROR", logger="src.services.github_app"):
        github_app.warn_if_private_key_invalid()
        monkeypatch.setattr(settings, "github_app_private_key", None)
        github_app.warn_if_private_key_invalid()
        monkeypatch.setattr(settings, "github_app_private_key", SecretStr(""))
        github_app.warn_if_private_key_invalid()
    assert caplog.text == ""


def test_job_ttl_replaces_a_cached_token_that_is_about_to_expire(app_configured):
    soon = (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.post = MagicMock(
            side_effect=[
                MagicMock(json=MagicMock(return_value={"token": "ghs_short", "expires_at": soon})),
                MagicMock(json=MagicMock(return_value={"token": "ghs_long", "expires_at": later})),
            ]
        )
        mock_cls.return_value = mock_client

        assert github_app.get_installation_token(5) == "ghs_short"
        # Fine for an interactive request, too short-lived to bake into a job.
        assert github_app.get_installation_token(5) == "ghs_short"
        assert github_app.get_installation_token(5, github_app.JOB_TOKEN_MIN_TTL_SECONDS) == "ghs_long"
        # The fresh token is now what everyone gets from the cache.
        assert github_app.get_installation_token(5, github_app.JOB_TOKEN_MIN_TTL_SECONDS) == "ghs_long"

    assert mock_client.post.call_count == 2


def _mock_mint(tokens):
    """httpx.Client stand-in whose POSTs answer `tokens` in turn (each a (token, status) pair)."""
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    responses = []
    for token, status in tokens:
        resp = MagicMock(status_code=status, json=MagicMock(return_value={"token": token, "expires_at": future}))
        if status >= 400:
            resp.raise_for_status = MagicMock(
                side_effect=httpx.HTTPStatusError("nope", request=MagicMock(), response=MagicMock(status_code=status))
            )
        responses.append(resp)
    client.post = MagicMock(side_effect=responses)
    return client


def test_read_only_permissions_lowers_every_level_and_leaves_unknown_alone():
    assert github_app.read_only_permissions({"contents": "write", "metadata": "read", "actions": "write"}) == {
        "contents": "read", "metadata": "read", "actions": "read",
    }
    assert github_app.read_only_permissions(None) is None
    assert github_app.read_only_permissions({}) is None


def test_a_read_only_token_is_requested_with_the_narrowed_permissions_and_cached_apart_from_the_full_one(app_configured):
    client = _mock_mint([("ghs_ro", 201), ("ghs_full", 201)])
    narrowed = {"contents": "read", "actions": "read"}
    with patch("src.services.github_app.httpx.Client", return_value=client):
        ro = github_app.get_installation_token(11, read_only_permissions=narrowed)
        assert github_app.get_installation_token(11, read_only_permissions=narrowed) == ro  # cached
        full = github_app.get_installation_token(11)

    assert (ro, full) == ("ghs_ro", "ghs_full")
    assert client.post.call_args_list[0].kwargs["json"] == {"permissions": narrowed}
    assert client.post.call_args_list[1].kwargs["json"] is None  # the full token asks for no narrowing
    assert github_app.token_expires_at("ghs_ro") is not None  # a job payload can still learn its expiry


def test_a_read_only_token_is_reused_only_for_the_same_permission_set(app_configured):
    client = _mock_mint([("ghs_old_grant", 201), ("ghs_new_grant", 201)])
    before = {"contents": "read"}
    after = {"contents": "read", "issues": "read"}
    with patch("src.services.github_app.httpx.Client", return_value=client):
        old = github_app.get_installation_token(14, read_only_permissions=before)
        # A later request made after the grant changed must not get the token minted for the older subset.
        new = github_app.get_installation_token(14, read_only_permissions=after)
        assert github_app.get_installation_token(14, read_only_permissions=dict(reversed(after.items()))) == new

    assert (old, new) == ("ghs_old_grant", "ghs_new_grant")
    assert [c.kwargs["json"] for c in client.post.call_args_list] == [{"permissions": before}, {"permissions": after}]


def test_a_refused_narrowing_falls_back_to_the_full_token(app_configured):
    client = _mock_mint([("unused", 422), ("ghs_full", 201)])
    with patch("src.services.github_app.httpx.Client", return_value=client):
        token = github_app.get_installation_token(12, read_only_permissions={"contents": "read"})
    assert token == "ghs_full"


def test_other_mint_failures_are_not_swallowed_by_the_fallback(app_configured):
    client = _mock_mint([("unused", 500)])
    with patch("src.services.github_app.httpx.Client", return_value=client):
        with pytest.raises(httpx.HTTPStatusError):
            github_app.get_installation_token(13, read_only_permissions={"contents": "read"})


def test_read_only_permissions_leave_out_a_permission_that_has_no_read_level():
    granted = {"contents": "write", "workflows": "write", "metadata": "read"}
    assert github_app.read_only_permissions(granted) == {"contents": "read", "metadata": "read"}
    assert github_app.read_only_permissions({"workflows": "write"}) is None  # nothing left to narrow to


def test_forgetting_an_installation_drops_both_of_its_cached_tokens_and_no_other(app_configured):
    expires = datetime.now(timezone.utc).timestamp() + 3000
    for cache in (github_app._cache, github_app._cache_read_only):
        cache[5] = github_app._CachedToken(token="t5", expires_at=expires)
        cache[6] = github_app._CachedToken(token="t6", expires_at=expires)
    github_app.forget_installation_tokens(5)
    assert 5 not in github_app._cache and 5 not in github_app._cache_read_only
    assert github_app._cache[6].token == "t6" and github_app._cache_read_only[6].token == "t6"


def test_a_token_minted_while_the_installation_was_forgotten_is_not_cached(app_configured, monkeypatch):
    expires = datetime.now(timezone.utc).timestamp() + 3000

    def mint_then_permissions_change(installation_id, permissions=None):
        github_app.forget_installation_tokens(installation_id)  # the grant changed while GitHub was answering
        return github_app._CachedToken(token="stale", expires_at=expires)

    monkeypatch.setattr(github_app, "_request_installation_token", mint_then_permissions_change)
    github_app._cache.pop(77, None)
    assert github_app._get_token(77, 60, github_app._cache, None) == "stale"  # the in-flight caller still gets it
    assert 77 not in github_app._cache


def _membership_resp(status, body=None, scopes=None):
    resp = MagicMock(status_code=status, headers={"X-OAuth-Scopes": scopes} if scopes is not None else {})
    resp.json = MagicMock(return_value=body or {})
    return resp


def _lookup(resp, **kw):
    with patch("src.services.github_app.httpx.Client") as mock_cls:
        mock_cls.return_value = _mock_get_client(resp)
        return github_app.lookup_org_membership("tok", "acme", "someone", **kw)


def test_an_active_membership_reports_its_role_and_the_orgs_id():
    got = _lookup(_membership_resp(200, {"state": "active", "role": "admin", "organization": {"id": 77}}))
    assert (got.state, got.role, got.org_id) == ("active", "admin", 77)


def test_a_404_to_an_installation_token_means_not_a_member():
    assert _lookup(_membership_resp(404)).state == "absent"


@pytest.mark.parametrize("scopes, state", [("repo, read:org", "absent"), ("admin:org", "absent"), ("repo", "unknown"), ("", "unknown")])
def test_a_404_to_a_pat_only_means_not_a_member_when_the_token_has_an_org_read_scope(scopes, state):
    assert _lookup(_membership_resp(404, scopes=scopes), absent_needs_scope_proof=True).state == state


def test_a_404_to_a_token_that_sends_no_scope_header_is_unknown_for_a_pat():
    """A fine-grained token has no X-OAuth-Scopes header, so nothing proves it could have seen the membership."""
    assert _lookup(_membership_resp(404), absent_needs_scope_proof=True).state == "unknown"


def _paged_client(*pages):
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.get = MagicMock(side_effect=[MagicMock(json=MagicMock(return_value=p)) for p in pages])
    return client


def test_list_installations_follows_pages_until_a_short_one(app_configured):
    full = [{"id": i} for i in range(100)]
    client = _paged_client(full, [{"id": 100}])
    with patch("src.services.github_app.httpx.Client", return_value=client):
        out = github_app.list_installations()
    assert len(out) == 101 and client.get.call_count == 2
    assert client.get.call_args.kwargs["params"] == {"per_page": 100, "page": 2}
    assert client.get.call_args.args[0].endswith("/app/installations")


def test_list_installations_refuses_a_listing_longer_than_max_pages(app_configured):
    client = _paged_client([{"id": i} for i in range(100)], [{"id": i} for i in range(100)])
    with patch("src.services.github_app.httpx.Client", return_value=client):
        with pytest.raises(ValueError):
            github_app.list_installations(max_pages=2)


def test_app_snapshot_skips_the_database_when_the_environment_has_everything(monkeypatch):
    monkeypatch.setattr(settings, "github_app_id", _APP_ID)
    monkeypatch.setattr(settings, "github_app_private_key", SecretStr("env-key"))
    monkeypatch.setattr(settings, "github_app_slug", "env-app")
    credentials = github_app.github_app_credentials
    monkeypatch.setattr(credentials, "stored", MagicMock(side_effect=AssertionError("read the database")))
    assert credentials.app_snapshot() == (_APP_ID, "env-key", "env-app")
