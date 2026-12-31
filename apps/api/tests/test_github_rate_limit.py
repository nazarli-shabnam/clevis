from datetime import datetime, timezone

import pytest
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from types import SimpleNamespace

from unittest.mock import MagicMock
import httpx

from src.services import github_rate_limit as quota_service


def test_slow_timeout_does_not_overwrite_fresh_concurrent_quota(monkeypatch):
    """A late failed request must preserve a successful concurrent cache write."""
    installation_id = 987654321
    installation = SimpleNamespace(
        installation_id=installation_id,
        granted_permissions={"metadata": "read"},
        account_login="acme",
    )

    first_get_started = Event()
    release_first_get = Event()
    calls_lock = Lock()
    call_count = 0

    class FakeResponse:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "resources": {
                    "core": {
                        "remaining": 417,
                        "limit": 5000,
                        "reset": 1800000000,
                    }
                }
            }

    class FakeClient:
        def __init__(self, timeout):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, *args, **kwargs):
            nonlocal call_count
            with calls_lock:
                call_count += 1
                request_number = call_count

            if request_number == 1:
                first_get_started.set()
                assert release_first_get.wait(timeout=20)
                raise httpx.ReadTimeout("simulated late timeout")

            return FakeResponse()

    monkeypatch.setattr(
        quota_service.github_app,
        "read_only_permissions",
        lambda permissions: {"metadata": "read"},
    )
    monkeypatch.setattr(
        quota_service.github_app,
        "get_installation_token",
        lambda *args, **kwargs: "mock-installation-token",
    )
    monkeypatch.setattr(
        quota_service.settings,
        "github_api_base",
        "https://api.github.com",
    )
    monkeypatch.setattr(quota_service.httpx, "Client", FakeClient)

    with quota_service._lock:
        quota_service._cache.pop(installation_id, None)

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            # Request A enters the HTTP call and is held there.
            slow_request = executor.submit(
                quota_service._get_installation_quota,
                installation,
                1,
            )
            assert first_get_started.wait(timeout=10)

            # Request B completes successfully while A is still blocked.
            successful_result = quota_service._get_installation_quota(
                installation,
                1,
            )

            assert successful_result == {
                "status": "available",
                "remaining": 417,
                "limit": 5000,
                "reset_at": successful_result["reset_at"],
            }
            assert successful_result["reset_at"] is not None

            with quota_service._lock:
                cached_before_timeout = quota_service._cache[installation_id]
                assert cached_before_timeout[1]["status"] == "available"
                assert cached_before_timeout[1]["remaining"] == 417

            # A now fails after B has already populated the cache.
            release_first_get.set()
            slow_result = slow_request.result(timeout=10)

        assert slow_result == successful_result

        with quota_service._lock:
            cached_after_timeout = quota_service._cache[installation_id]

        # The late failure must neither overwrite the successful result
        # nor extend its original expiry.
        assert cached_after_timeout == cached_before_timeout
        assert cached_after_timeout[1]["remaining"] == 417

        # A subsequent lookup must use the successful cache entry.
        subsequent_result = quota_service._get_installation_quota(
            installation,
            1,
        )
        assert subsequent_result == successful_result
        assert call_count == 2

    finally:
        release_first_get.set()
        with quota_service._lock:
            quota_service._cache.pop(installation_id, None)
def _quota_installation(
    installation_id=12345,
    permissions=None,
    account_login="acme",
):
    return SimpleNamespace(
        installation_id=installation_id,
        granted_permissions=permissions or {"metadata": "read"},
        account_login=account_login,
    )


def _quota_response(
    status_code=200,
    payload=None,
    headers=None,
):
    response = MagicMock()
    response.status_code = status_code
    response.headers = headers or {}
    response.json.return_value = payload if payload is not None else {
        "resources": {
            "core": {
                "remaining": 417,
                "limit": 5000,
                "reset": 1800000000,
            }
        }
    }
    response.raise_for_status.return_value = None
    return response


def _clear_quota_cache():
    with quota_service._lock:
        quota_service._cache.clear()


def _mock_quota_auth(monkeypatch):
    monkeypatch.setattr(
        quota_service.github_app,
        "read_only_permissions",
        lambda permissions: {"metadata": "read"},
    )
    monkeypatch.setattr(
        quota_service.github_app,
        "get_installation_token",
        lambda *args, **kwargs: "test-token",
    )


def _mock_quota_client(monkeypatch, response):
    monkeypatch.setattr(
        quota_service.settings,
        "github_api_base",
        "https://api.github.com",
    )

    class FakeClient:
        def __init__(self, timeout):
            assert timeout == 8.0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, *args, **kwargs):
            return response

    monkeypatch.setattr(
        quota_service.httpx,
        "Client",
        FakeClient,
    )


def test_retrieves_available_quota(monkeypatch):
    _clear_quota_cache()
    _mock_quota_auth(monkeypatch)

    response = _quota_response()
    _mock_quota_client(monkeypatch, response)

    try:
        result = quota_service._get_installation_quota(
            _quota_installation(),
            tenant_id=1,
        )

        assert result["status"] == "available"
        assert result["remaining"] == 417
        assert result["limit"] == 5000
        assert result["reset_at"] == datetime.fromtimestamp(
            1800000000,
            tz=timezone.utc,
        )
    finally:
        _clear_quota_cache()


def test_returns_cached_quota_without_http_request(monkeypatch):
    _clear_quota_cache()

    installation = _quota_installation()

    expected = {
        "status": "available",
        "remaining": 100,
        "limit": 5000,
        "reset_at": None,
    }

    with quota_service._lock:
        quota_service._cache[installation.installation_id] = (
            quota_service.time.monotonic() + 60,
            expected,
        )

    try:
        result = quota_service._get_installation_quota(
            installation,
            tenant_id=1,
        )
        assert result == expected
    finally:
        _clear_quota_cache()


def test_missing_permissions_returns_unavailable(monkeypatch):
    _clear_quota_cache()

    monkeypatch.setattr(
        quota_service.github_app,
        "read_only_permissions",
        lambda permissions: {},
    )

    try:
        result = quota_service._get_installation_quota(
            _quota_installation(),
            tenant_id=1,
        )
        assert result["status"] == "not_available"
    finally:
        _clear_quota_cache()


def test_ghes_404_returns_no_limit(monkeypatch):
    _clear_quota_cache()
    _mock_quota_auth(monkeypatch)

    response = _quota_response(status_code=404)

    monkeypatch.setattr(
        quota_service.settings,
        "github_api_base",
        "https://github.enterprise.example.com/api/v3",
    )

    class FakeClient:
        def __init__(self, timeout):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, *args, **kwargs):
            return response

    monkeypatch.setattr(
        quota_service.httpx,
        "Client",
        FakeClient,
    )

    try:
        result = quota_service._get_installation_quota(
            _quota_installation(),
            tenant_id=1,
        )
        assert result["status"] == "no_limit"
    finally:
        _clear_quota_cache()


def test_zero_limit_header_returns_no_limit(monkeypatch):
    _clear_quota_cache()
    _mock_quota_auth(monkeypatch)

    response = _quota_response(
        headers={"X-RateLimit-Limit": "0"},
    )
    _mock_quota_client(monkeypatch, response)

    try:
        result = quota_service._get_installation_quota(
            _quota_installation(),
            tenant_id=1,
        )
        assert result["status"] == "no_limit"
    finally:
        _clear_quota_cache()


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"resources": {}},
        {
            "resources": {
                "core": {
                    "remaining": -1,
                    "limit": 5000,
                    "reset": 1800000000,
                }
            }
        },
        {
            "resources": {
                "core": {
                    "remaining": 100,
                    "limit": 0,
                    "reset": 1800000000,
                }
            }
        },
        {
            "resources": {
                "core": {
                    "remaining": True,
                    "limit": 5000,
                    "reset": 1800000000,
                }
            }
        },
    ],
)
def test_invalid_quota_payload_returns_unavailable(monkeypatch, payload):
    _clear_quota_cache()
    _mock_quota_auth(monkeypatch)

    response = _quota_response(payload=payload)
    _mock_quota_client(monkeypatch, response)

    try:
        result = quota_service._get_installation_quota(
            _quota_installation(),
            tenant_id=1,
        )
        assert result["status"] == "not_available"
    finally:
        _clear_quota_cache()


def test_github_connection_error_returns_unavailable(monkeypatch):
    _clear_quota_cache()
    _mock_quota_auth(monkeypatch)

    monkeypatch.setattr(
        quota_service.settings,
        "github_api_base",
        "https://api.github.com",
    )

    class FakeClient:
        def __init__(self, timeout):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, *args, **kwargs):
            raise httpx.ConnectError("simulated failure")

    monkeypatch.setattr(
        quota_service.httpx,
        "Client",
        FakeClient,
    )

    try:
        result = quota_service._get_installation_quota(
            _quota_installation(),
            tenant_id=1,
        )
        assert result["status"] == "not_available"
    finally:
        _clear_quota_cache()


def test_get_org_quota_returns_empty_without_installations():
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = []

    assert quota_service.get_org_github_api_quota(db, 1) == []


def test_get_org_quota_returns_empty_when_database_query_fails():
    db = MagicMock()
    db.query.side_effect = RuntimeError("database unavailable")

    assert quota_service.get_org_github_api_quota(db, 1) == []


def test_get_org_quota_returns_collected_results(monkeypatch):
    installation = _quota_installation()

    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [
        installation
    ]

    expected = {
        "status": "available",
        "remaining": 417,
        "limit": 5000,
        "reset_at": None,
    }

    monkeypatch.setattr(
        quota_service,
        "_get_installation_quota",
        lambda installation, tenant_id: expected,
    )

    result = quota_service.get_org_github_api_quota(db, 1)

    assert result == [
        {
            "account_login": "acme",
            **expected,
        }
    ]


def test_get_org_quota_returns_unavailable_when_worker_times_out(monkeypatch):
    started = Event()
    release = Event()

    installation = _quota_installation()

    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [
        installation
    ]

    def slow_quota(installation, tenant_id):
        started.set()
        release.wait(timeout=10)
        return quota_service._unavailable()

    monkeypatch.setattr(
        quota_service,
        "_get_installation_quota",
        slow_quota,
    )

    try:
        result = quota_service.get_org_github_api_quota(db, 1)

        assert started.is_set()
        assert result == [
            {
                "account_login": "acme",
                **quota_service._unavailable(),
            }
        ]
    finally:
        release.set()
def test_org_quota_reuses_cached_installation_result(monkeypatch):
    """Organization-level retrieval should reuse a fresh cached quota."""
    installation = _quota_installation()
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [
        installation
    ]

    expected = {
        "status": "available",
        "remaining": 321,
        "limit": 5000,
        "reset_at": None,
    }

    monkeypatch.setattr(quota_service, "_cache", {})
    monkeypatch.setattr(quota_service, "_inflight", {})
    monkeypatch.setitem(
        quota_service._cache,
        installation.installation_id,
        (quota_service.time.monotonic() + 60, expected),
    )

    def unexpected_fetch(*args, **kwargs):
        raise AssertionError("Cached quota should prevent another retrieval")

    monkeypatch.setattr(
        quota_service,
        "_get_installation_quota",
        unexpected_fetch,
    )

    result = quota_service.get_org_github_api_quota(db, 1)

    assert result == [{"account_login": "acme", **expected}]


def test_org_quota_handles_unexpected_worker_exception(monkeypatch):
    """A worker exception should return unavailable rather than hang."""
    installation = _quota_installation()
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [
        installation
    ]

    monkeypatch.setattr(quota_service, "_cache", {})
    monkeypatch.setattr(quota_service, "_inflight", {})

    def raise_unexpected_error(*args, **kwargs):
        raise RuntimeError("unexpected worker failure")

    monkeypatch.setattr(
        quota_service,
        "_get_installation_quota",
        raise_unexpected_error,
    )

    result = quota_service.get_org_github_api_quota(db, 1)

    assert result == [
        {
            "account_login": "acme",
            **quota_service._unavailable(),
        }
    ]


def test_org_quota_handles_worker_thread_start_failure(monkeypatch):
    """A thread startup failure should resolve the pending request."""
    installation = _quota_installation()
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [
        installation
    ]

    monkeypatch.setattr(quota_service, "_cache", {})
    monkeypatch.setattr(quota_service, "_inflight", {})

    class FailingThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("thread startup failed")

    monkeypatch.setattr(quota_service.threading, "Thread", FailingThread)

    result = quota_service.get_org_github_api_quota(db, 1)

    assert result == [
        {
            "account_login": "acme",
            **quota_service._unavailable(),
        }
    ]
