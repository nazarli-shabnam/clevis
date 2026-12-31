from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock
from types import SimpleNamespace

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
